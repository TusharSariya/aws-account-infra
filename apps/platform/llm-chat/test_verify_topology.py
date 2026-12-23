import io
import json
import shlex
import unittest
from unittest.mock import Mock, patch

import verify_topology as probe


class Body(io.BytesIO):
    def iter_chunks(self, chunk_size):
        yield from iter(lambda: self.read(chunk_size), b"")


class TopologyTests(unittest.TestCase):
    def test_object_evidence_tracks_bytes_and_versions(self):
        path = f"s3://{probe.BUCKET}/uploads/test.txt"
        client = Mock(spec=["get_object"])

        def evidence(data, version="one", encryption="AES256"):
            stream = Body(data)
            client.get_object.return_value = {
                "Body": stream,
                "VersionId": version,
                "ServerSideEncryption": encryption,
                "ContentLength": len(data),
            }
            try:
                return probe.object_evidence(client, [path], b"comparison")
            finally:
                self.assertTrue(stream.closed)

        original = evidence(b"bytes")
        self.assertEqual(original, evidence(b"bytes"))
        self.assertNotEqual(original, evidence(b"other"))
        self.assertNotEqual(original, evidence(b"bytes", version="two"))
        with self.assertRaisesRegex(ValueError, "Unexpected encryption"):
            evidence(b"bytes", encryption="")
        client.get_object.assert_called_with(
            Bucket=probe.BUCKET, Key="uploads/test.txt", ExpectedBucketOwner=probe.OWNER
        )

    def test_retains_bound_copy_and_fenced_original(self):
        claim = {
            "metadata": {"uid": "current-claim"},
            "spec": {"volumeName": probe.RETAINED_COPY},
            "status": {"phase": "Bound"},
        }

        def pv(uid, claim_uid, phase):
            return {
                "metadata": {"uid": uid},
                "status": {"phase": phase},
                "spec": {
                    "persistentVolumeReclaimPolicy": "Retain",
                    "claimRef": {
                        "namespace": probe.cut.NS,
                        "name": probe.cut.CLAIM,
                        "uid": claim_uid,
                    },
                },
            }

        bound = pv("copy", "current-claim", "Bound")
        source = pv("original", "previous-claim", "Released")
        with patch.object(probe, "kube", side_effect=[claim, bound, source]):
            self.assertEqual(
                probe.retained_binding(), ["current-claim", "copy", "original"]
            )
        source["status"]["phase"] = "Bound"
        with (
            patch.object(probe, "kube", side_effect=[claim, bound, source]),
            self.assertRaisesRegex(probe.VerificationError, "fenced original"),
        ):
            probe.retained_binding()

    def test_exec_uses_exact_pod_and_rechecks_topology(self):
        pod = "open-webui-test"
        identity = ["claim", "copy", "original", "revision", "lite-uid", "ui-uid"]
        data = {"rows": 529, "files": 3}
        key = "1" * 64
        with (
            patch.object(
                probe, "serving_topology", return_value=(pod, identity)
            ) as topology,
            patch.object(probe.backup, "run", return_value=json.dumps(data)) as execute,
        ):
            self.assertEqual(probe.sample(probe.cut.SOURCE, key)["data"], data)
        self.assertEqual(topology.call_count, 2)
        (argv, stdin), _ = execute.call_args
        remote = argv[-1].removeprefix(probe.REMOTE)
        self.assertEqual(shlex.split(remote)[4:7], ["exec", "-i", pod])
        source = shlex.split(remote)[-1]
        compile(source, "<probe>", "exec")
        self.assertNotIn(key, remote)
        self.assertEqual(stdin, key.encode() + b"\n")

    def test_sample_rejects_replaced_pod(self):
        with (
            patch.object(
                probe,
                "serving_topology",
                side_effect=[("pod", []), ("replacement", [])],
            ),
            patch.object(probe.backup, "run", return_value="{}"),
            self.assertRaisesRegex(probe.VerificationError, "topology changed"),
        ):
            probe.sample(probe.cut.TARGET, "1" * 64)
