"""Exact allowlists for supervised worker OS disk growth."""
from copy import deepcopy
from ci_runner_plan import WORKER
from ci_retirement_plan import unknown

BEFORE_GIB = 192
AFTER_GIB = 320


def guard(plan):
    if plan.get('errored') or plan.get('complete') is False or plan.get('deferred_changes') or plan.get('resource_drift'):
        raise ValueError('Complete successful disk plan required')
    changed = []
    for resource in plan.get('resource_changes', []):
        change = resource['change']
        if change['actions'] == ['no-op']:
            continue
        if (resource['address'] != WORKER or resource.get('mode', 'managed') != 'managed'
                or change['actions'] != ['update'] or unknown(change.get('after_unknown'))):
            raise ValueError('Only an in-place worker OS disk expansion is allowed')
        expected = deepcopy(change['before'])
        if (expected.get('vm_id') != 102 or expected.get('node_name') != 'pve'
                or expected.get('name') != 'talos-worker-01'
                or expected.get('reboot_after_update') is not False
                or len(expected.get('disk', [])) != 2):
            raise ValueError('Worker identity or disk inventory differs')
        disks = {d['interface']: d for d in expected['disk']}
        for interface, size, identity in [('scsi0', BEFORE_GIB, 'vm-102-disk-1'), ('scsi1', 1200, 'vm-102-disk-2')]:
            disk = disks[interface]
            if (disk.get('size') != size or disk.get('datastore_id') != 'local-lvm'
                    or disk.get('path_in_datastore') != identity):
                raise ValueError('Worker disk identity differs: ' + interface)
        disks['scsi0']['size'] = AFTER_GIB
        if expected != change['after']:
            raise ValueError('Disk plan changes more than the authorized OS size')
        changed.append(WORKER)
    if changed != [WORKER]:
        raise ValueError('Expected exactly one worker OS disk resize')
    return changed


SECONDARY = 'proxmox_virtual_environment_vm.guest["talos-worker-02"]'


def guard_secondary(plan):
    """Accept only the stopped VM 103 scratch expansion in its private root."""
    if (plan.get('errored') is not False or plan.get('complete') is False
            or plan.get('deferred_changes') or plan.get('resource_drift')
            or len(plan.get('resource_changes', [])) != 1):
        raise ValueError('Expected a complete, drift-free, single-resource plan')
    resource = plan['resource_changes'][0]
    change = resource['change']
    if (resource['address'] != SECONDARY or resource.get('mode') != 'managed'
            or change['actions'] != ['update'] or unknown(change['after_unknown'])):
        raise ValueError('Expected only a known VM 103 update')
    expected = deepcopy(change['before'])
    if (expected.get('vm_id') != 103 or expected.get('id') != '103'
            or expected.get('name') != 'talos-worker-02' or expected.get('node_name') != 'pve'
            or expected.get('started') is not False or expected.get('hotplug') != '0'
            or expected.get('reboot_after_update') is not False or len(expected['disk']) != 2):
        raise ValueError('Check worker 02 identity and stopped state')
    for index, size in enumerate((320, 1200)):
        disk = expected['disk'][index]
        if (disk.get('size') != size or disk.get('interface') != f'scsi{index}'
                or disk.get('datastore_id') != 'local-lvm' or disk.get('file_format') != 'raw'
                or disk.get('path_in_datastore') != f'vm-103-disk-{index + 1}'):
            raise ValueError('Unexpected worker 02 disk layout')
    expected['disk'][0]['size'] = 1200
    if expected != change['after']:
        raise ValueError('Only the 320 to 1200 GiB scsi0 expansion is allowed')
    return [SECONDARY]


if __name__ == '__main__':
    import json
    import sys

    guard_secondary(json.load(sys.stdin))
    print('Verified stopped VM 103, scsi0 growth only')
