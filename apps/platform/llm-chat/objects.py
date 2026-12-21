"""File side of the drained Chat transfer. No credentials or standalone entrypoint."""

import base64
from contextlib import closing

from snapshot import require
from transfer import BUCKET, transfer

OWNER = "992382747916"


def version(response):
    value = response.get("VersionId")
    require(value and value != "null", "S3 version missing")
    require(response["ServerSideEncryption"] == "AES256", "Unexpected encryption")
    return value


def transfer_s3(payload, db, s3):
    """Use only the WebUI Roles Anywhere client, with all writers drained."""

    # transfer verifies the full capture and checks the destination under a DB
    # transaction before invoking this callback. Never start uploads beforehand.
    def readback(key):
        blob = payload["blobs"][key]
        content = base64.b64decode(blob["data"], validate=True)
        digest = blob["sha256"]
        target = dict(Bucket=BUCKET, Key=key, ExpectedBucketOwner=OWNER)
        created = None
        try:
            obj = s3.get_object(**target)
        except s3.exceptions.NoSuchKey:
            # A single conditional PutObject keeps concurrent writers from
            # replacing each other. A conflict aborts the transaction.
            created = version(
                s3.put_object(
                    **target,
                    IfNoneMatch="*",
                    Body=content,
                    ServerSideEncryption="AES256",
                    ChecksumSHA256=base64.b64encode(bytes.fromhex(digest)).decode(),
                )
            )
            obj = s3.get_object(**target)

        with closing(obj["Body"]) as stream:
            current = version(obj)
            require(created is None or current == created, "S3 version changed")
            require(obj["ContentLength"] == len(content), "S3 length mismatch")
            # transfer verifies SHA-256 against the manifest before COMMIT.
            return stream.read(len(content) + 1)

    return transfer(payload, db, readback)
