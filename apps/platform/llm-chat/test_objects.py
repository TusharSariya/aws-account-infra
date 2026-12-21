import base64
import hashlib
import io
import unittest
from unittest.mock import Mock, patch

import objects


class Missing(Exception):
    pass


class ObjectTests(unittest.TestCase):
    def setUp(self):
        self.s3 = Mock()
        self.s3.exceptions.NoSuchKey = Missing
        self.data = b"verified"
        self.digest = hashlib.sha256(self.data).digest()
        self.key = "uploads/file"
        self.payload = {
            "files": {"id": "file"},
            "blobs": {
                self.key: {
                    "data": base64.b64encode(self.data).decode(),
                    "sha256": self.digest.hex(),
                }
            },
        }
        self.target = dict(
            Bucket=objects.BUCKET, Key=self.key, ExpectedBucketOwner="992382747916"
        )
        self.meta = dict(VersionId="v1", ServerSideEncryption="AES256")
        self.s3.put_object.return_value = self.meta
        self.stream = io.BytesIO(self.data)
        self.obj = dict(self.meta, Body=self.stream, ContentLength=len(self.data))
        self.s3.get_object.return_value = self.obj

    def replay(self):
        def transaction(payload, db, read):
            data = read(self.key)
            if hashlib.sha256(data).digest() != self.digest:
                raise ValueError("Object mismatch")
            return 1

        with patch.object(objects, "transfer", side_effect=transaction):
            return objects.transfer_s3(self.payload, None, self.s3)

    def test_new_file_is_conditional_then_read_back(self):
        self.s3.get_object.side_effect = [Missing(), self.obj]
        self.assertEqual(self.replay(), 1)
        self.s3.put_object.assert_called_once_with(
            **self.target,
            Body=self.data,
            IfNoneMatch="*",
            ServerSideEncryption="AES256",
            ChecksumSHA256=base64.b64encode(self.digest).decode(),
        )
        self.s3.get_object.assert_called_with(**self.target)
        self.assertEqual(self.s3.get_object.call_count, 2)
        self.assertTrue(self.stream.closed)

    def test_interrupted_readback_resumes_without_overwrite(self):
        self.s3.get_object.side_effect = [Missing(), TimeoutError(), self.obj]
        with self.assertRaises(TimeoutError):
            self.replay()
        self.assertEqual(self.replay(), 1)
        self.s3.put_object.assert_called_once()
        self.s3.delete_object.assert_not_called()

    def test_changed_bytes_refuse_overwrite(self):
        self.obj["Body"] = io.BytesIO(b"modified")
        with self.assertRaisesRegex(ValueError, "Object mismatch"):
            self.replay()
        self.s3.put_object.assert_not_called()
        self.assertTrue(self.obj["Body"].closed)

    def test_no_write_on_denied_read(self):
        self.s3.get_object.side_effect = PermissionError()
        with self.assertRaises(PermissionError):
            self.replay()
        self.s3.put_object.assert_not_called()

    def test_changed_version_during_creation(self):
        self.s3.get_object.side_effect = [Missing(), dict(self.obj, VersionId="v2")]
        with self.assertRaisesRegex(ValueError, "version changed"):
            self.replay()
        self.assertTrue(self.stream.closed)

    def test_fail_closed_on_bad_metadata(self):
        for change in [
            dict(VersionId="null"),
            dict(ServerSideEncryption="aws:kms"),
            dict(ContentLength=100),
        ]:
            body = io.BytesIO(self.data)
            self.s3.get_object.return_value = dict(self.obj, Body=body, **change)
            with self.assertRaises(ValueError):
                self.replay()
            self.assertTrue(body.closed)
        self.s3.put_object.assert_not_called()

    def test_bad_source_never_reaches_storage(self):
        with self.assertRaises((KeyError, ValueError)):
            objects.transfer_s3(self.payload, None, self.s3)
        self.s3.get_object.assert_not_called()
        self.s3.put_object.assert_not_called()
