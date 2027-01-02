import copy
import unittest

from worker_volume_plan import ROOT, SOURCE, TARGET, affinity, build


def fixtures():
    ref = {"name": "data", "namespace": "app", "uid": "claim"}
    pv = {
        "kind": "PersistentVolume",
        "metadata": {"name": "disk", "uid": "pv"},
        "status": {"phase": "Bound"},
        "spec": {
            "volumeMode": "Filesystem",
            "nodeAffinity": affinity(SOURCE),
            "hostPath": {"path": ROOT + "/data", "type": "DirectoryOrCreate"},
            "accessModes": ["ReadWriteOnce"],
            "claimRef": ref,
            "persistentVolumeReclaimPolicy": "Retain",
            "storageClassName": "worker-local-retain",
        },
    }
    claim = {
        "kind": "PersistentVolumeClaim",
        "metadata": {
            **ref,
            "ownerReferences": [{"uid": "db"}],
            "annotations": {
                "volume.kubernetes.io/selected-node": SOURCE,
                "pv.kubernetes.io/bind-completed": "yes",
                "cnpg.io/nodeSerial": "1",
            },
        },
        "status": {"phase": "Bound"},
        "spec": {"volumeName": "disk", "storageClassName": "worker-local-retain"},
    }
    return pv, claim


class VolumePlan(unittest.TestCase):
    def test_preserves_source_and_prebinds_exact_existing_directory(self):
        items = fixtures()
        original = copy.deepcopy(items)
        (result,) = build(items, ["data"])
        self.assertEqual(items, original)
        pv, pvc = result["pv"], result["pvc"]
        self.assertEqual(result["claimUID"], "claim")
        self.assertEqual(pv["spec"]["claimRef"], {"name": "data", "namespace": "app"})
        self.assertEqual(pv["spec"]["nodeAffinity"], affinity(TARGET))
        self.assertEqual(pv["spec"]["persistentVolumeReclaimPolicy"], "Retain")
        self.assertEqual(pv["spec"]["local"], {"path": ROOT + "/data"})
        self.assertNotIn("hostPath", pv["spec"])
        self.assertEqual(pvc["metadata"]["annotations"], {"cnpg.io/nodeSerial": "1"})
        self.assertEqual(pvc["metadata"]["ownerReferences"], [{"uid": "db"}])
        self.assertEqual(pvc["spec"]["volumeName"], pv["metadata"]["name"])
        self.assertNotIn("uid", pvc["metadata"])

    def test_released_never_becomes_writable(self):
        pv, claim = fixtures()
        pv["status"]["phase"] = "Released"
        (result,) = build([pv], ["data"])
        self.assertEqual(result["action"], "retain-only")
        self.assertNotIn("pvc", result)
        with self.assertRaises(ValueError):
            build([pv, claim], ["data"])

    def test_reject_drift(self):
        for field, value in [
            ("nodeAffinity", affinity(TARGET)),
            ("persistentVolumeReclaimPolicy", "Delete"),
            ("hostPath", {"path": ROOT + "/.."}),
            ("hostPath", {"path": "/tmp/data"}),
            ("storageClassName", "wrong"),
            ("local", {"path": ROOT + "/data"}),
        ]:
            pv, claim = fixtures()
            pv["spec"][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                build([pv, claim], ["data"])
        for dirs in [[], ["unexpected", "data"], ["data", "data"]]:
            with self.assertRaises(ValueError):
                build(fixtures(), dirs)
        pv, claim = fixtures()
        claim["metadata"]["uid"] = "other"
        with self.assertRaises(ValueError):
            build([pv, claim], ["data"])
        pv, claim = fixtures()
        target = copy.deepcopy(pv)
        target["metadata"]["name"] = "w02-disk"
        with self.assertRaises(ValueError):
            build([pv, claim, target], ["data"])
