import copy
import unittest
from worker_disk_plan import guard, guard_secondary, WORKER, SECONDARY

class DiskGuardTests(unittest.TestCase):
    def plan(self):
        before = dict(vm_id=102, name='talos-worker-01', node_name='pve', reboot_after_update=False,
            disk=[dict(interface=i, size=s, datastore_id='local-lvm', path_in_datastore=p)
                  for i,s,p in [('scsi0',192,'vm-102-disk-1'),('scsi1',1200,'vm-102-disk-2')]])
        after = copy.deepcopy(before); after['disk'][0]['size'] = 320
        return {'resource_changes':[dict(address=WORKER,change=dict(actions=['update'],before=before,after=after))]}
    def test_exact_growth_only(self):
        self.assertEqual(guard(self.plan()),[WORKER])
        for key,value in [('started',False),('name','other'),('vm_id',100)]:
            plan=self.plan();plan['resource_changes'][0]['change']['after'][key]=value
            with self.assertRaises(ValueError):guard(plan)
        for size in [64,128,192,319,321]:
            plan=self.plan();plan['resource_changes'][0]['change']['after']['disk'][0]['size']=size
            with self.assertRaises(ValueError):guard(plan)
    def test_replacements_unknown_and_other_disks_rejected(self):
        for key,value in [('actions',['delete','create']),('after_unknown',{'disk':True})]:
            plan=self.plan();plan['resource_changes'][0]['change'][key]=value
            with self.assertRaises(ValueError):guard(plan)
        plan=self.plan();plan['resource_changes'][0]['change']['after']['disk'][1]['size']=1300
        with self.assertRaises(ValueError):guard(plan)
        with self.assertRaises(ValueError):guard({'resource_changes':[]})


class SecondaryDiskTests(unittest.TestCase):
    def plan(self):
        before = dict(vm_id=103, id='103', name='talos-worker-02', node_name='pve',
                      started=False, hotplug='0', reboot_after_update=False,
                      disk=[dict(interface=f'scsi{i}', size=size, datastore_id='local-lvm',
                                 path_in_datastore=f'vm-103-disk-{i + 1}', file_format='raw')
                            for i, size in enumerate((320, 1200))])
        after = copy.deepcopy(before)
        after['disk'][0]['size'] = 1200
        change = dict(actions=['update'], before=before, after=after, after_unknown={})
        return dict(errored=False, resource_changes=[dict(address=SECONDARY, mode='managed', change=change)])

    def test_only_exact_offline_secondary_growth(self):
        self.assertEqual(guard_secondary(self.plan()), [SECONDARY])
        for mutate in (
            lambda p, c: p.update(resource_drift=[{}]),
            lambda p, c: p['resource_changes'].append({}),
            lambda p, c: p['resource_changes'][0].update(address=WORKER),
            lambda p, c: c.update(actions=['delete', 'create']),
            lambda p, c: c.update(after_unknown={'disk': [{'size': True}]}),
            lambda p, c: c['after'].update(started=True),
            lambda p, c: c['after']['disk'][0].update(size=319),
            lambda p, c: c['after']['disk'][1].update(size=1300),
            lambda p, c: c['after']['disk'].reverse(),
            lambda p, c: [c[k].update(started=True) for k in ('before', 'after')],
            lambda p, c: [c[k]['disk'][1].update(path_in_datastore='other') for k in ('before', 'after')],
        ):
            plan = self.plan()
            mutate(plan, plan['resource_changes'][0]['change'])
            with self.assertRaises(ValueError):
                guard_secondary(plan)
