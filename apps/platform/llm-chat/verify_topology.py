"""Compare Chat data across independently serving workers from the private workstation."""

import argparse
import hashlib
import hmac
import inspect
import json
import os
import secrets
import shlex
import stat
import sys
from contextlib import closing
from pathlib import Path

import backup
from objects import OWNER, version
from operator_cutover import REMOTE, SSH, cut, kube
from production import check_connection
from transfer import BUCKET

APP = "homelab-llm-chat"
RETAINED_COPY = "w02-" + cut.VOLUME
MINIMUM = {"user": 1, "chat": 5, "chat_message": 64, "config": 1, "file": 3}


class VerificationError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise VerificationError(message)


def database_evidence(db, key):
    from psycopg2 import sql

    db.set_session(readonly=True, isolation_level="REPEATABLE READ")
    require(check_connection(db) > 0, "Chat schema is empty")
    mac = hmac.new(key, b"database\n", "sha256")
    counts = {}
    with db, db.cursor() as cursor:
        cursor.execute("set local statement_timeout = '10s'")
        cursor.execute("""
            select table_name from information_schema.tables
            where table_schema = 'chat' and table_type = 'BASE TABLE'
            order by table_name collate "C"
        """)
        for (table,) in cursor.fetchall():
            mac.update(json.dumps(table).encode() + b"\n")
            cursor.execute(
                sql.SQL(
                    "select row_to_json(t)::text from chat.{} t "
                    'order by (row_to_json(t)::text) collate "C"'
                ).format(sql.Identifier(table))
            )
            counts[table] = cursor.rowcount
            for (row,) in cursor:
                mac.update(row.encode() + b"\n")
        require(
            all(counts.get(t, 0) >= n for t, n in MINIMUM.items()),
            "Expected migrated records are missing",
        )
        cursor.execute('select path from chat.file order by path collate "C"')
        paths = [p for (p,) in cursor if p]
    require(3 <= len(paths) <= 100, "Object count is outside the verification budget")
    return (
        mac.hexdigest(),
        sum(counts.values()) - counts.get("alembic_version", 0),
        paths,
    )


def object_evidence(s3, paths, key):
    prefix = f"s3://{BUCKET}/"
    mac = hmac.new(key, b"objects\n", "sha256")
    budget = 64 * 1024 * 1024
    for path in sorted(set(paths)):
        require(
            path.startswith(prefix + "uploads/")
            and len(path) > len(prefix + "uploads/"),
            "Unexpected Chat object path",
        )
        obj = s3.get_object(
            Bucket=BUCKET, Key=path[len(prefix) :], ExpectedBucketOwner=OWNER
        )
        with closing(obj["Body"]) as stream:
            current_version = version(obj)
            size = obj["ContentLength"]
            require(
                0 <= size <= budget, "Object readback exceeds the verification budget"
            )
            digest = hashlib.sha256()
            read = 0
            for chunk in stream.iter_chunks(chunk_size=64 * 1024):
                read += len(chunk)
                require(read <= size, "Object exceeds declared length")
                digest.update(chunk)
            require(read == size, "Incomplete object readback")
            budget -= read
        mac.update(
            json.dumps([path, current_version, size, digest.hexdigest()]).encode()
            + b"\n"
        )
    return mac.hexdigest()


def container_evidence():
    import boto3
    import psycopg2
    from botocore.config import Config

    key = bytes.fromhex(sys.stdin.readline().strip())
    require(len(key) == 32, "Invalid comparison key")
    signing_key = os.environ["WEBUI_SECRET_KEY"].encode()
    require(signing_key, "Missing signing key")
    with closing(
        psycopg2.connect(os.environ["DATABASE_URL"], connect_timeout=15)
    ) as db:
        database, rows, paths = database_evidence(db, key)
    session = boto3.Session()
    require(session.get_credentials().method == "custom-process", "Wrong S3 identity")
    client = session.client(
        "s3",
        region_name="us-east-1",
        config=Config(
            connect_timeout=5,
            read_timeout=10,
            retries={"total_max_attempts": 2, "mode": "standard"},
        ),
    )
    return {
        "rows": rows,
        "files": len(set(paths)),
        "database": database,
        "objects": object_evidence(client, paths, key),
        "signing": hmac.new(key, b"signing\n" + signing_key, "sha256").hexdigest(),
    }


def retained_binding():
    claim = kube("get", "pvc", cut.CLAIM)
    bound = kube("get", "pv", RETAINED_COPY)
    source = kube("get", "pv", cut.VOLUME)
    claim_uid = claim["metadata"]["uid"]
    require(
        claim["status"]["phase"] == "Bound"
        and claim["spec"]["volumeName"] == RETAINED_COPY
        and bound["status"]["phase"] == "Bound"
        and source["status"]["phase"] == "Released"
        and all(
            pv["spec"]["persistentVolumeReclaimPolicy"] == "Retain"
            and pv["spec"]["claimRef"]["namespace"] == cut.NS
            and pv["spec"]["claimRef"]["name"] == cut.CLAIM
            for pv in (bound, source)
        )
        and bound["spec"]["claimRef"]["uid"] == claim_uid
        and source["spec"]["claimRef"]["uid"] != claim_uid,
        "Retained Chat copy or fenced original binding changed",
    )
    return [claim_uid, bound["metadata"]["uid"], source["metadata"]["uid"]]


def serving_topology(worker):
    other = cut.SOURCE if worker == cut.TARGET else cut.TARGET
    require(cut.owner(kube) == worker, "Unexpected Chat owner")
    offline = kube("get", "node", other)
    require(
        not any(
            c["type"] == "Ready" and c["status"] == "True"
            for c in offline["status"]["conditions"]
        ),
        "Other worker is still Ready",
    )
    app = kube("get", "application.argoproj.io", APP, ns="argocd")
    status = app["status"]
    require(
        status["sync"]["status"] == "Synced"
        and status["health"]["status"] == "Healthy"
        and not app.get("operation"),
        "Chat application is not stable",
    )
    binding = retained_binding()
    pods = kube("get", "pods")["items"]
    require(
        not any(
            v.get("persistentVolumeClaim", {}).get("claimName") == cut.CLAIM
            for pod in pods
            for v in pod["spec"].get("volumes", [])
        ),
        "Retained claim is referenced by a pod",
    )
    identity = [*binding, status["sync"]["revision"]]
    for name in ("litellm", "open-webui"):
        dep = kube("get", "deployment", name)
        spec = dep["spec"]
        require(
            spec["replicas"] == dep["status"].get("readyReplicas") == 1
            and spec["strategy"]["type"] == "Recreate"
            and spec["template"]["spec"]["nodeSelector"] == cut.SELECTOR,
            "Chat deployment is not portable and ready",
        )
        members = [
            p for p in pods if p["metadata"].get("labels", {}).get("app") == name
        ]
        require(len(members) == 1, "Expected exactly one pod per Chat deployment")
        pod = members[0]
        require(
            pod["spec"].get("nodeName") == worker
            and not pod["metadata"].get("deletionTimestamp")
            and any(
                c["type"] == "Ready" and c["status"] == "True"
                for c in pod["status"].get("conditions", [])
            )
            and not any(
                "persistentVolumeClaim" in v for v in pod["spec"].get("volumes", [])
            ),
            "Chat pod placement, readiness or storage is unsafe",
        )
        identity.append(pod["metadata"]["uid"])
    return pod["metadata"]["name"], identity


def sample(worker, key):
    pod, before = serving_topology(worker)
    code = """import hashlib, hmac, json, os, sys
from contextlib import closing
fd = os.dup(1)
with open(os.devnull, 'wb') as sink:
    os.dup2(sink.fileno(), 1)
    os.dup2(sink.fileno(), 2)
"""
    code += f"BUCKET = {BUCKET!r}\nOWNER = {OWNER!r}\nMINIMUM = {MINIMUM!r}\n"
    for fn in (
        VerificationError,
        require,
        version,
        check_connection,
        database_evidence,
        object_evidence,
        container_evidence,
    ):
        code += "\n" + inspect.getsource(fn)
    code += "\nos.write(fd, json.dumps(container_evidence()).encode())\n"
    command = shlex.join(
        [
            "-n",
            cut.NS,
            "exec",
            "-i",
            pod,
            "-c",
            "open-webui",
            "--",
            "python3",
            "-B",
            "-c",
            code,
        ]
    )
    response = json.loads(
        backup.run([*SSH, REMOTE + 'exec "$k" ' + command], key.encode() + b"\n")
    )
    require(
        serving_topology(worker) == (pod, before), "Chat topology changed during sample"
    )
    return {"worker": worker, "release": before[:4], "data": response}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("capture", "compare"))
    parser.add_argument("worker", choices=(cut.SOURCE, cut.TARGET))
    parser.add_argument("receipt", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        require(
            not args.receipt.parent.stat().st_mode & 0o077,
            "Use a private directory for the comparison receipt",
        )
        if args.action == "capture":
            key = secrets.token_hex(32)
            current = sample(args.worker, key)
            with args.receipt.open("x") as file:
                json.dump({"key": key, **current}, file)
        else:
            info = args.receipt.lstat()
            require(
                stat.S_ISREG(info.st_mode) and not info.st_mode & 0o077,
                "Expected a private comparison receipt",
            )
            baseline = json.loads(args.receipt.read_text())
            require(
                baseline["worker"] in (cut.SOURCE, cut.TARGET)
                and baseline["worker"] != args.worker,
                "Compare on the other worker",
            )
            current = sample(args.worker, baseline["key"])
            require(
                current["release"] == baseline["release"],
                "Release or retained binding changed",
            )
            for name in ("database", "objects", "signing", "rows", "files"):
                require(
                    current["data"][name] == baseline["data"][name],
                    f"Chat {name} changed",
                )
        print(
            f"{args.worker} {args.action} verified",
            current["data"]["rows"],
            "rows and",
            current["data"]["files"],
            "objects",
        )
    except VerificationError as error:
        raise SystemExit(str(error)) from None
    except Exception:
        # External exceptions can contain names, paths, connection details or SQL.
        raise SystemExit("Chat topology verification failed") from None


if __name__ == "__main__":
    main()
