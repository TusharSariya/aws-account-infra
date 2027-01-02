"""Portable Studio cutover against a fake cluster, with interruption at every write."""

import copy
import functools
import hashlib
import json
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import argocd_release as ar  # noqa: E402
import gemini_cutover as gc  # noqa: E402
import gemini_cutover_checks as checks  # noqa: E402

SHA, LEGACY_SHA, SOURCE = "a" * 40, "b" * 40, "c" * 40
NS, CONTROL = "homelab-services", "homelab-platform"
NODE = "talos-worker-02"
IMAGE = "ghcr.io/tusharsariya/gemini-studio@sha256:"
PINS = {role: IMAGE + str(n) * 64 for n, role in
        enumerate(("web", "generation", "compression", "sync"), 1)}
REAL_RUN, REAL_RENDER = ar.run, ar.render_source
LEGACY_NAMES = ("gemini-studio", "gemini-compression", "gemini-sync")
PORTABLE_NAMES = ("gemini-studio", "gemini-generation", "gemini-sync-owner")
VIRGIN = {
    "generation": 0, "revisions": 0, "receipts": 0, "receipt": None, "projections": 0,
    "jobs": 0, "jobEvents": 0, "advancedJobs": 0, "generationRequests": 0, "owner": False,
    "ownerHistory": 0, "megaHandoff": False, "megaOwned": False, "backlogView": True,
}
MONITOR = "gemini-backup-monitor"
RETAINED = (("configmap", "gemini-full-backup"), ("networkpolicy", MONITOR),
            ("service", MONITOR), ("deployment", MONITOR))
# Legacy full backup is on by default, whatever the committed values say later.
FULL_BACKUP = {
    "enabled": True, "incremental": True, "recipient": "age1" + "q" * 58,
    "maxBytes": "1700000000", "sourceRevision": SOURCE, "infrastructureRevision": "d" * 40,
    "configRevision": "e" * 64,
}


class Interrupted(BaseException):
    """The release process died around one write."""


@functools.lru_cache(maxsize=None)
def _render(source, values):
    with __import__("tempfile").NamedTemporaryFile("w", suffix=".yaml") as stream:
        stream.write(values)
        stream.flush()
        ar_run, ar.run = ar.run, REAL_RUN
        try:
            return REAL_RENDER(json.loads(source), Path(stream.name))
        finally:
            ar.run = ar_run


def cached_render(source, values):
    return copy.deepcopy(_render(json.dumps(source, sort_keys=True), Path(values).read_text()))


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        # subprocess also sleeps through this patch, for fractions of a second. Keeping
        # the clock whole stops renewTime rounding to just before its status sample.
        self.now += round(seconds)


class Cluster:
    def __init__(self, directory, clock, backup="on"):
        self.clock = clock
        self.objects = {}
        self.writes = 0
        self.fail_at = None
        self.fail_after = False
        self.denied = set()
        self.report = dict(VIRGIN)
        self.handoffs = []
        self.log = []
        self.version = 0
        self.lease_races = 0
        self.web_starts = True
        # "on", "off" (never enabled) or "retained" (turned off, objects kept).
        self.backup = backup
        self.capture = None  # (seconds, makes progress) for the next fenced drain
        self.captures = {}
        self.rendered = {}
        values = yaml.safe_load(ar.gemini_values().read_text())
        values["fullBackup"] = dict(
            FULL_BACKUP, enabled=backup == "on", incremental=backup == "on")
        # The legacy side stays legacy after the window commits portable values.
        values.update(portable=False, migration=False, compact=True, expose=True,
                      syncEnabled=True, megaCmd=True)
        values["portableRelease"] = {
            "sourceRevision": SOURCE, "images": PINS,
        }
        self.values = directory / "gemini-values.yaml"
        self.values.write_text(yaml.safe_dump(checks.candidate_values(values)))
        self.legacy_values = directory / "legacy.yaml"
        self.legacy_values.write_text(yaml.safe_dump(values))
        shutil.copy(ar.ROOT / "config/environments/kubernetes/homelab/coordinator-values.yaml", directory)
        self.switch = directory / "gemini-cutover.yaml"
        self.switch.write_text("enabled: true\nid: studio-test\nportableGateway: false\n")
        self.build()

    # Objects.

    def put(self, kind, name, obj, ns=NS):
        self.version += 1
        meta = obj.setdefault("metadata", {})
        meta.update(name=name)
        if ns:
            meta["namespace"] = ns
        meta.setdefault("uid", f"uid-{kind}-{name}")
        meta["resourceVersion"] = str(self.version)
        self.objects[ns, kind, name] = obj
        return obj

    def obj(self, kind, name, ns=NS):
        return self.objects.get((ns, kind, name))

    def build(self):
        legacy = cached_render(ar.application("gemini", LEGACY_SHA)["spec"]["source"], self.legacy_values)
        if self.backup == "retained":
            on = self.legacy_values.parent / "backup-on.yaml"
            values = yaml.safe_load(self.legacy_values.read_text())
            on.write_text(yaml.safe_dump({**values, "fullBackup": FULL_BACKUP}))
            extra = cached_render(ar.application("gemini", LEGACY_SHA)["spec"]["source"], on)
            for _, name in ar.BACKUP_RESOURCES:
                for kind in [k for k, n in extra if n == name]:
                    legacy[kind, name] = extra[kind, name]
            legacy["Deployment", MONITOR]["spec"]["replicas"] = 0
        for (kind, name), obj in legacy.items():
            group = obj["apiVersion"].rsplit("/", 1)[0] if "/" in obj["apiVersion"] else ""
            obj["metadata"].setdefault("annotations", {})[ar.TRACKING] = (
                f"homelab-gemini-studio:{group}/{kind}:{NS}/{name}")
            if kind == "PersistentVolumeClaim":
                kind = "pvc"
                obj["spec"]["volumeName"] = "pv-" + name
                obj["status"] = {"phase": "Bound"}
            self.put(kind.lower(), name, obj)
        self.rendered = {
            ("pvc" if k == "PersistentVolumeClaim" else k.lower(), n): o["spec"].get("replicas")
            if k == "Deployment" else None
            for (k, n), o in legacy.items()
        }
        if self.backup == "retained":
            for key in RETAINED:
                del self.rendered[key]
        for name in ("gemini-data", "gemini-catalog"):
            self.put("pv", "pv-" + name, {"spec": {
                "persistentVolumeReclaimPolicy": "Retain",
                "claimRef": {"uid": self.obj("pvc", name)["metadata"]["uid"]}}}, ns=None)
        code = (ar.ROOT / "controllers/homelab-capacity/src/homelab_capacity/gateway.py").read_bytes()
        self.put("deployment", "gemini-gateway", {
            "spec": {"replicas": 1, "template": {
                "metadata": {"annotations": {"checksum/code": hashlib.sha256(code).hexdigest()}},
                "spec": {"containers": [{"name": "gateway", "env": [
                    {"name": "ACTIVITY_POLICY", "value": "gemini-studio"}]}], "volumes": []}}},
            "status": {"replicas": 1, "readyReplicas": 1, "updatedReplicas": 1}})
        self.put("service", "gemini-gateway", {"spec": {"selector": dict(gc.OPEN)}})
        self.put("lease", "gemini-gateway", {
            "metadata": {"annotations": {}},
            "spec": {"holderIdentity": "gateway-1", "leaseDurationSeconds": 30}})
        self.gateway_pod("gateway-1")
        app = ar.application("gemini", LEGACY_SHA)
        self.put("applications.argoproj.io", app["metadata"]["name"], app, ns="argocd")
        self.healthy(app, LEGACY_SHA)
        for name in ("retained-host-coordinator",):
            values = yaml.safe_load((self.values.parent / "coordinator-values.yaml").read_text())
            self.put("deployment", name, {"spec": {"template": {"spec": {"containers": [
                {"image": values["coordinator"]["image"]}]}}},
                "status": {"readyReplicas": 1}}, ns=CONTROL)
        for name in ("talos-worker-01", "talos-worker-02"):
            self.put("node", name, {
                "metadata": {"labels": {"homelab.tfdraw.dev/stateless-compute": "true"}},
                "status": {"conditions": [{"type": "Ready", "status": "True"}],
                           "allocatable": {"cpu": "16", "memory": "64Gi", "ephemeral-storage": "200Gi"}}},
                ns=None)
        for name in ("homelab-interactive", "homelab-background"):
            self.put("localqueues.kueue.x-k8s.io", name,
                     {"status": {"conditions": [{"type": "Active", "status": "True"}]}})
        self.settle()

    def gateway_pod(self, uid):
        for key in [k for k in self.objects if k[1] == "pod" and k[2].startswith("gemini-gateway")]:
            del self.objects[key]
        self.put("pod", "gemini-gateway-" + uid, {
            "metadata": {"uid": uid, "labels": {"app": "gemini-gateway"}},
            "spec": {"containers": [{"name": "gateway"}], "volumes": []},
            "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]}})

    def idle_dispatcher(self, caps=0):
        config = self.obj("configmap", "gemini-background-jobs")
        settings = {
            "enabled": True, "templateUID": config["metadata"]["uid"], "studioRevision": self.gitlink,
            "templateSha256": checks.template_hashes(config),
            "maxOutstanding": {"compression": caps, "sync": caps},
        }
        self.put("configmap", "gemini-dispatcher-settings",
                 {"data": {"dispatcher.json": json.dumps(settings)}}, ns=CONTROL)
        cron = self.obj("cronjob", "gemini-dispatcher", ns=CONTROL)
        if not cron:
            self.put("cronjob", "gemini-dispatcher", {"spec": {}}, ns=CONTROL)
        else:
            cron["spec"]["suspend"] = False

    # Controllers.

    def settle(self):
        for (ns, kind, name), dep in list(self.objects.items()):
            if ns != NS or kind != "deployment" or name == "gemini-gateway":
                continue
            replicas = dep["spec"].get("replicas", 1)
            template = dep["spec"]["template"]
            key = NS, "pod", name + "-pod"
            if replicas and key not in self.objects:
                self.put("pod", name + "-pod", {
                    "metadata": {"labels": dict(template["metadata"]["labels"])},
                    "spec": {**copy.deepcopy(template["spec"]), "nodeName": NODE},
                    "status": {"phase": "Running",
                               "conditions": [{"type": "Ready", "status": "True"}]}})
            elif not replicas:
                self.objects.pop(key, None)
            dep["status"] = {"replicas": replicas, "readyReplicas": replicas} if replicas else {}

    def heartbeat(self):
        lease = self.obj("lease", "gemini-gateway")
        annotations = lease["metadata"].setdefault("annotations", {})
        token = annotations.get(gc.DRAIN, "")
        now = time.time()
        lease["spec"]["renewTime"] = datetime.fromtimestamp(now, timezone.utc).isoformat()
        drained, background = token, 0
        web = self.obj("pod", "gemini-studio-pod")
        if (token and self.capture and web
                and any("persistentVolumeClaim" in v for v in web["spec"]["volumes"])):
            seconds, progress = self.capture
            if now - self.captures.setdefault(token, now) < seconds:
                drained, background = "", 1 if progress else 0
        annotations.update({
            gc.legacy.ACTIVE: "0", gc.legacy.ACK: token,
            gc.legacy.STATUS: json.dumps({"at": now, "drained": drained, "runs": 0,
                                          "pending": 0, "background": background}),
        })
        self.version += 1
        lease["metadata"]["resourceVersion"] = str(self.version)

    def healthy(self, app, sha):
        app["status"] = {
            "sync": {"status": "Synced", "revision": sha}, "health": {"status": "Healthy"},
            "operationState": {"phase": "Succeeded", "syncResult": {"revision": sha}},
        }

    def argo_sync(self):
        app = self.obj("applications.argoproj.io", "homelab-gemini-studio", ns="argocd")
        source = app["spec"]["source"]
        is_portable = any(r["name"] == "gemini-generation" for r in app["spec"]["ignoreDifferences"])
        docs = cached_render(source, self.values if is_portable else self.legacy_values)
        ignored = {r["name"] for r in app["spec"]["ignoreDifferences"]}
        self.rendered = {}
        for (kind, name), want in docs.items():
            kind = "pvc" if kind == "PersistentVolumeClaim" else kind.lower()
            self.rendered[kind, name] = want["spec"].get("replicas") if kind == "deployment" else None
            live = self.obj(kind, name)
            if kind == "pvc":
                continue
            group = want["apiVersion"].rsplit("/", 1)[0] if "/" in want["apiVersion"] else ""
            annotations = {**(live or {}).get("metadata", {}).get("annotations", {}),
                           **want["metadata"].get("annotations", {}),
                           ar.TRACKING: f"homelab-gemini-studio:{group}/{want['kind']}:{NS}/{name}"}
            if live and kind == "deployment" and name in ignored:
                want["spec"]["replicas"] = live["spec"]["replicas"]
                if is_portable:
                    old = live["spec"]["template"]
                    selector = old["spec"].get("nodeSelector", {})
                    if "kubernetes.io/hostname" in selector:
                        want["spec"]["template"]["spec"]["nodeSelector"]["kubernetes.io/hostname"] = (
                            selector["kubernetes.io/hostname"])
            want["metadata"]["annotations"] = annotations
            if live:
                want["metadata"]["uid"] = live["metadata"]["uid"]
            self.put(kind, name, want)
        self.healthy(app, source["targetRevision"])
        self.settle()
        self.refresh(app)

    def refresh(self, app):
        """Argo's comparison: unrendered tracked objects need pruning, replicas drift."""
        ignored = {r["name"] for r in app["spec"]["ignoreDifferences"]}
        resources, out_of_sync = [], False
        for (ns, kind, name), obj in self.objects.items():
            annotations = obj["metadata"].get("annotations", {})
            if ns != NS or ar.TRACKING not in annotations:
                continue
            pruning = (kind, name) not in self.rendered
            replicas = self.rendered.get((kind, name))
            drift = pruning or (
                kind == "deployment" and name not in ignored
                and obj["spec"]["replicas"] != replicas)
            if not drift:
                continue
            resources.append({
                "kind": obj["kind"], "name": name, "namespace": NS, "status": "OutOfSync",
                **({"requiresPruning": True} if pruning else {})})
            out_of_sync |= annotations.get("argocd.argoproj.io/compare-options") != "IgnoreExtraneous"
        app["status"]["resources"] = resources
        app["status"]["sync"]["status"] = "OutOfSync" if out_of_sync else "Synced"

    def coordinator(self):
        drain = self.obj("lease", "gemini-gateway")["metadata"]["annotations"].get(gc.DRAIN)
        if drain or not self.web_starts:
            return 503
        for name in PORTABLE_NAMES:
            dep = self.obj("deployment", name)
            dep["spec"]["replicas"] = 1
            dep["spec"]["template"]["spec"]["nodeSelector"]["kubernetes.io/hostname"] = NODE
            dep["spec"]["template"]["metadata"].setdefault("annotations", {}).update({
                "homelab.tfdraw.dev/gemini-owner-generation": "gen-1",
                "homelab.tfdraw.dev/gemini-previous-generation": ""})
        self.settle()
        self.report.update(owner=True, ownerHistory=1, megaOwned=True)
        return 200

    # Invariants checked after every write.

    def writers(self):
        legacy, portable = set(), set()
        for (ns, kind, name), pod in self.objects.items():
            if (ns != NS or kind != "pod" or name.startswith("gemini-gateway")
                    or pod["status"]["phase"] == "Failed"):
                continue
            app = pod["metadata"]["labels"]["app"]
            mounted = any("persistentVolumeClaim" in v for v in pod["spec"].get("volumes", []))
            if app in ("gemini-sync", "gemini-compression") or mounted:
                legacy.add(app)
            elif app in PORTABLE_NAMES:
                portable.add(app)
        return legacy, portable

    def invariant(self):
        legacy, portable = self.writers()
        assert not (legacy and portable), (legacy, portable, self.log[-5:])
        if self.obj("service", "gemini-gateway")["spec"]["selector"] == gc.OPEN:
            assert legacy or portable, "ingress opened without a backend"
        for name in ("gemini-data", "gemini-catalog"):
            assert self.obj("pvc", name), "a rollback claim was lost"
        if self.backup != "off":
            for key in RETAINED:
                assert self.obj(*key), f"retained {key} was lost"
        if self.obj("pod", MONITOR + "-pod"):
            assert not portable, "backup monitor runs beside portable writers"

    def monitor_replicas(self):
        monitor = self.obj("deployment", MONITOR)
        return monitor["spec"]["replicas"] if monitor else 0

    def write(self, description, apply):
        self.writes += 1
        self.log.append(description)
        failing = self.writes == self.fail_at
        if failing and not self.fail_after:
            raise Interrupted(description)
        before = self.monitor_replicas()
        result = apply()
        self.settle()
        self.invariant()
        after = self.monitor_replicas()
        if before and not after:
            # Stopped only once drained, behind closed ingress, after the writers.
            assert self.obj("service", "gemini-gateway")["spec"]["selector"] == gc.CLOSED
            assert not self.writers()[0] - {"gemini-studio"} and not self.obj("pod", "gemini-studio-pod")
        if after and not before:
            assert "gemini-studio" in self.writers()[0], "monitor started before Studio web"
        if failing:
            raise Interrupted(description)
        return result

    # kubectl.

    def kube(self, *args, ns=NS, obj=None):
        verb = args[0]
        if verb == "create" and obj["kind"] == "SelfSubjectReview":
            return {"status": {"userInfo": {"groups": ["system:masters"]}}}
        if verb == "create" and obj["kind"] == "SubjectAccessReview":
            attributes = obj["spec"]["resourceAttributes"]
            key = (obj["spec"]["user"].split(":")[-1], attributes["resource"], attributes.get("name"))
            return {"status": {"allowed": key not in self.denied}}
        if verb in ("create", "apply"):
            kind = obj["kind"].lower()
            if obj["kind"] == "Application":
                kind = "applications.argoproj.io"
            name = obj["metadata"]["name"]
            live = self.obj(kind, name, ns)
            assert verb == "apply" or not live, f"duplicate {kind} {name}"

            def apply():
                value = copy.deepcopy(obj)
                if live:
                    value["metadata"]["uid"] = live["metadata"]["uid"]
                    value.setdefault("status", live.get("status"))
                return copy.deepcopy(self.put(kind, name, value, ns))

            return self.write(f"{verb} {kind} {name}", apply)
        kind = args[1].lower()
        if kind == "applications.argoproj.io" and verb == "get":
            found = self.obj(kind, args[2], ns)
            if found:
                self.refresh(found)
        kind = {"pods": "pod", "jobs": "job", "endpointslices": "endpointslice",
                "persistentvolumeclaim": "pvc"}.get(kind, kind)
        if verb == "patch":
            name = args[2]
            operations = json.loads(args[args.index("-p") + 1])
            namespace = None if kind in ("node", "pv") else ns

            def apply():
                if kind == "lease" and name == "gemini-gateway":
                    if self.lease_races:
                        self.lease_races -= 1
                        self.heartbeat()
                        raise gc.legacy.LeaseVersionConflict("conflict")
                live = self.obj(kind, name, namespace)
                value = copy.deepcopy(live)
                for op in operations:
                    *parents, leaf = [p.replace("~1", "/") for p in op["path"].split("/")[1:]]
                    target = value
                    for part in parents:
                        target = target.setdefault(part, {}) if op["op"] != "test" else target[part]
                    if op["op"] == "test":
                        if target[leaf] != op["value"]:
                            if kind == "lease":
                                raise gc.legacy.LeaseVersionConflict("conflict")
                            raise ValueError("patch test failed " + op["path"])
                    elif op["op"] == "remove":
                        del target[leaf]
                    else:
                        target[leaf] = copy.deepcopy(op["value"])
                return copy.deepcopy(self.put(kind, name, value, namespace))

            return self.write(f"patch {kind} {name}", apply)
        assert verb == "get", args
        if kind == "lease" and ns == NS and args[2] == "gemini-gateway":
            self.heartbeat()
        namespace = None if kind in ("node", "pv") else ns
        if len(args) > 2 and not args[2].startswith("-"):
            found = self.obj(kind, args[2], namespace)
            if not found:
                assert "--ignore-not-found" in args, args
                return None
            found = copy.deepcopy(found)
            if kind == "cronjob" and self.dispatcher_works and not found["spec"].get("suspend"):
                found["status"] = {"lastSuccessfulTime": datetime.fromtimestamp(
                    self.clock(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
            return found
        if kind == "endpointslice":
            service = args[3].split("=")[1]
            if service != "gemini-gateway" or self.obj("service", service)["spec"]["selector"] != gc.OPEN:
                return {"items": []}
            (pod,) = [o for k, o in self.objects.items() if k[2].startswith("gemini-gateway-")
                      and o["status"]["phase"] == "Running"]
            return {"items": [{"endpoints": [{"conditions": {"ready": True}, "targetRef": {
                "kind": "Pod", "namespace": NS, "name": pod["metadata"]["name"],
                "uid": pod["metadata"]["uid"]}}]}]}
        label = args[args.index("-l") + 1].split("=") if "-l" in args else None
        if kind == "replicasets":
            return {"items": self.replicasets()}
        return {"items": [
            copy.deepcopy(o) for (n, k, _), o in self.objects.items()
            if k == kind and ("-A" in args or n == ns)
            and (not label or o["metadata"].get("labels", {}).get(label[0]) == label[1])
        ]}

    dispatcher_works = True
    head, gitlink = SHA, SOURCE

    def replicasets(self):
        """One current and one superseded ReplicaSet for every live Deployment."""
        return [
            {"metadata": {
                "name": f"{name}-{revision}", "uid": f"{name}-{revision}-uid",
                "annotations": {"deployment.kubernetes.io/revision": revision},
                "ownerReferences": [{"controller": True, "uid": o["metadata"].setdefault("uid", name + "-uid")}],
            }}
            for (n, k, name), o in self.objects.items() if (n, k) == (NS, "deployment")
            for revision in ("9", "10")
        ]

    def run(self, *args, data=None, env=None):
        if args[0] == "git":
            if "rev-parse" in args:
                return self.head.encode()
            if "ls-tree" in args:
                return f"160000 commit {self.gitlink}\tapps/platform/gemini-studio".encode()
            if "diff" in args:
                return b"" if args[args.index("--name-only") + 1] == self.head else b"changed"
            return b""
        assert args[0] == "kubectl", args
        words = [a for a in args[1:] if not a.startswith("--request-timeout")]
        namespace, words = words[1], words[2:]
        if words[0] == "get":
            kind, name = words[1], words[2]
            table = {**checks.PORTABLE_SECRETS, **checks.ROLLBACK_SECRETS,
                     **checks.BACKUP_SECRETS}
            keys = (table[namespace, name] if kind == "secret" else checks.CONFIGMAPS[name])
            return "\n".join(keys - {k for u, r, k in self.denied if u == "secret" and r == name}).encode()
        if "--dry-run=server" in words:
            user = next(a for a in words if a.startswith("--as=")).split(":")[-1]
            if ("dry-run", user, None) in self.denied:
                raise ValueError("admission denied")
            if data and (obj := json.loads(data))["kind"] == "Pod":
                (owner,) = obj["metadata"]["ownerReferences"]
                # Kueue refuses a Pod whose owner it cannot look up.
                if (owner["name"], owner["uid"]) not in {
                    (r["metadata"]["name"], r["metadata"]["uid"]) for r in self.replicasets()
                }:
                    raise ValueError("ReplicaSet not found")
                self.pod_owners = [*getattr(self, "pod_owners", []), owner["name"]]
            return b""
        if words[0] == "apply":
            return self.write("apply role", lambda: b"")
        if words[0] == "exec":
            code = words[-1]
            if code == checks.DEMAND:
                return json.dumps({"status": self.write("demand", self.coordinator)}).encode()
            assert code == checks.OWNER_ACCESS
            images = self.report["projections"]
            return json.dumps({"denied": [403, 403, 403], "owner": [200, 200, 200],
                               "chats": self.publication["chats"], "images": images,
                               "image": 200 if images else None}).encode()
        if words[0] == "delete":
            return self.write("delete job", lambda: b"")
        raise AssertionError(args)

    def api(self, token, name=None, payload=None):
        assert token == "token"
        if name is None:
            return {"loggedIn": True, "username": "release-ci"}
        if payload is None:
            return copy.deepcopy(self.obj("applications.argoproj.io", name, ns="argocd"))
        assert payload["prune"] is False
        return self.write("argo sync", self.argo_sync)

    # Operator and protected workflow steps between runs.

    publication = {
        "version": 1, "sourceDigest": "1" * 64, "stageDigest": "2" * 64,
        "writerFenceDigest": "", "recoveryProofDigest": "3" * 64,
        "rollbackProofDigest": "4" * 64, "catalogChanges": 5, "chats": 2, "images": 3, "jobs": 1,
    }

    def publish(self, fence):
        self.publication = {**type(self).publication, "writerFenceDigest": fence}
        receipt = {k: self.publication[k] for k in
                   ("sourceDigest", "stageDigest", "catalogChanges", "chats", "images", "jobs")}
        self.report.update(
            generation=5, revisions=5, receipts=1, jobs=1, jobEvents=1, projections=3,
            receipt={**receipt, "generation": "5"}, megaHandoff=True)

    def management_apply(self, policy):
        gateway = self.obj("deployment", "gemini-gateway")
        gateway["spec"]["template"]["spec"]["containers"][0]["env"][0]["value"] = policy
        uid = "gateway-" + str(self.version)
        self.gateway_pod(uid)
        self.obj("lease", "gemini-gateway")["spec"]["holderIdentity"] = uid
        service = self.obj("service", "gemini-gateway")
        if service["spec"]["selector"] != gc.OPEN:
            # Helm's three-way patch merges the chart's selector into the live one.
            service["spec"]["selector"] = {**service["spec"]["selector"], **gc.OPEN}


class Harness:
    def __init__(self, directory, monkeypatch, backup="on"):
        clock = Clock()
        monkeypatch.setattr(time, "time", clock)
        monkeypatch.setattr(time, "monotonic", clock)
        monkeypatch.setattr(time, "sleep", clock.sleep)
        monkeypatch.setattr(ar, "render_source", cached_render)
        self.cluster = c = Cluster(directory, clock, backup)
        monkeypatch.setattr(ar, "gemini_values", lambda: c.values)
        monkeypatch.setattr(gc, "SWITCH", c.switch)
        self.environment = {
            "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": ar.REPO,
            "GITHUB_REF": "refs/heads/main", "GITHUB_SHA": SHA,
        }
        self.artifacts = {
            "version": 1, "sourceRepository": gc.portable.SOURCE,
            "sourceRef": "refs/heads/homelab/kubernetes",
            "workflow": ".github/workflows/homelab.yml", "image": gc.portable.IMAGE,
            "sourceRevision": SOURCE, "runId": 1, "runAttempt": 1, "anonymousPullDenied": True,
            "roles": {role: {
                "indexDigest": pin.split("@")[1], "manifestDigest": pin.split("@")[1],
                "configDigest": pin.split("@")[1], "provenanceDigest": pin.split("@")[1],
            } for role, pin in PINS.items()},
        }

    def cutover(self):
        """Each dispatch is a new process: nothing survives except the cluster."""
        c = self.cluster
        return gc.Cutover(
            kube=c.kube, run=c.run, api=c.api, probe=lambda pod, path: True,
            database=lambda image: copy.deepcopy(c.report),
            sleep=c.clock.sleep, clock=c.clock, environment=self.environment,
        )

    def prepare(self):
        checks.stage(self.cutover())
        self.cluster.idle_dispatcher()
        return self

    def state(self):
        obj = self.cluster.obj("configmap", gc.STATE, ns=CONTROL)
        return json.loads(obj["data"]["state"]) if obj else None

    def freeze(self):
        self.cutover().freeze(artifacts=self.artifacts, values_path=self.cluster.values)

    def activate(self):
        self.cutover().activate(publication=self.cluster.publication, token="token")

    def rollback(self, export=None):
        self.cutover().rollback(export=export, token="token")

    def operator(self, message):
        c, state = self.cluster, self.state()
        c.handoffs.append(message)
        if "Publish the final catalog" in message:
            if not c.report["receipt"]:
                c.publish(state["writer_fence_digest"])
        elif "portableGateway: true" in message:
            c.management_apply("gemini-studio-portable")
        elif "Admit background work" in message:
            c.idle_dispatcher(caps=1)
            # The queued publication Jobs run while ingress is still closed.
            c.report.update(advancedJobs=1, jobEvents=3, revisions=6, generation=6)
        elif "portableGateway: false" in message:
            c.management_apply("gemini-studio")
        elif "handoff_initialized = false" in message:
            c.report.update(megaHandoff=False, megaOwned=False)
        else:
            raise AssertionError(message)

    def drive(self, operation, stop_at_publication=False):
        """Rerun through handoffs and interruptions, as an operator would."""
        for _ in range(20):
            try:
                operation()
                return
            except gc.Handoff as waiting:
                self.operator(str(waiting))
                if stop_at_publication and "Publish the final catalog" in str(waiting):
                    return
            except Interrupted:
                self.cluster.fail_at = None
        raise AssertionError("did not converge: " + str(self.state()))

    def complete(self):
        self.drive(self.freeze, stop_at_publication=True)
        self.drive(self.activate)

    def assert_portable(self):
        c = self.cluster
        assert self.state()["stage"] == "complete"
        assert c.writers() == (set(), set(PORTABLE_NAMES))
        assert c.monitor_replicas() == 0 and not c.obj("pod", MONITOR + "-pod")
        assert c.obj("service", "gemini-gateway")["spec"]["selector"] == gc.OPEN
        self.assert_released()

    def assert_legacy(self):
        c = self.cluster
        assert self.state()["stage"] == "rolled-back"
        assert c.writers() == (set(LEGACY_NAMES), set())
        assert c.obj("service", "gemini-gateway")["spec"]["selector"] == gc.OPEN
        assert c.monitor_replicas() == (1 if c.backup == "on" else 0)
        assert bool(c.obj("pod", MONITOR + "-pod")) == (c.backup == "on")
        app = c.obj("applications.argoproj.io", "homelab-gemini-studio", ns="argocd")
        assert app["spec"] == ar.application("gemini", LEGACY_SHA)["spec"]
        if c.backup == "on":
            for kind, name in RETAINED:
                annotations = c.obj(kind, name)["metadata"]["annotations"]
                assert not {"argocd.argoproj.io/compare-options",
                            "argocd.argoproj.io/sync-options"} & annotations.keys()
        assert not c.obj("lease", "gemini-gateway")["metadata"]["annotations"].get(gc.DRAIN)
        self.assert_released()

    def assert_released(self):
        holds = [o for (n, k, _), o in self.cluster.objects.items() if n == CONTROL and k == "lease"]
        assert all(o["metadata"]["labels"]["homelab.tfdraw.dev/power-hold"] == "false" for o in holds)


@pytest.fixture
def harness(tmp_path, monkeypatch):
    return Harness(tmp_path, monkeypatch).prepare()


def test_committed_switch_is_off_or_a_reviewed_cutover():
    config = ROOT / "config/environments/kubernetes/homelab"
    committed = gc.load_switch(config / "gemini-cutover.yaml")
    if not committed["enabled"]:
        assert committed == {"enabled": False, "id": "", "portableGateway": False}
    if yaml.safe_load((config / "gemini-values.yaml").read_text()).get("portable"):
        assert committed["enabled"], "portable values need the reviewed switch"


def test_disabled_switch_refuses_every_mutation(harness):
    harness.cluster.switch.write_text("enabled: false\nid: ''\nportableGateway: false\n")
    writes = harness.cluster.writes
    for operation in (harness.freeze, harness.activate, harness.rollback,
                      harness.cutover().quiesce):
        with pytest.raises(ValueError, match="disabled"):
            operation()
    assert harness.cluster.writes == writes


@pytest.mark.parametrize("key,value", [
    ("GITHUB_REF", "refs/pull/1/merge"), ("GITHUB_ACTIONS", ""), ("GITHUB_SHA", "d" * 40),
])
def test_only_protected_main_may_mutate(harness, key, value):
    harness.environment[key] = value
    with pytest.raises(ValueError, match="protected workflow"):
        harness.freeze()


def test_preflight_reports_every_failure_without_writing(harness):
    c = harness.cluster
    c.denied |= {("retained-host-coordinator", "deployments", "gemini-generation"),
                 ("secret", "gemini-portable-mega", "session"),
                 ("dry-run", "gemini-dispatcher", None)}
    c.report["backlogView"] = False
    writes = c.writes
    failures = checks.failures(checks.preflight(
        harness.cutover(), values_path=c.values, artifacts=None, token="token"))
    text = "\n".join(failures)
    assert c.writes == writes
    for expected in ("may not patch deployments/gemini-generation", "missing keys session",
                     "admission dry run sync Job", "studio-release.json", "Schema migrations"):
        assert expected in text
    assert len(failures) >= 6


def test_preflight_refuses_a_dispatcher_that_cannot_read_the_backlog(harness):
    harness.cluster.dispatcher_works = False
    (failure,) = checks.failures(checks.preflight(
        harness.cutover(), values_path=harness.cluster.values,
        artifacts=harness.artifacts, token="token"))
    assert "idle dispatcher" in failure and "has not read the backlog" in failure


def test_preflight_passes_and_flags_unrun_database_probe(harness):
    results = checks.preflight(
        harness.cutover(), values_path=harness.cluster.values,
        artifacts=harness.artifacts, token="token")
    assert checks.failures(results) == []
    # Only Studio web is live before the switch, and its newest ReplicaSet owns the Pod.
    assert harness.cluster.pod_owners == ["gemini-studio-10"]
    skipped = checks.failures(checks.preflight(
        harness.cutover(), values_path=harness.cluster.values,
        artifacts=harness.artifacts, database_probe=False))
    assert len(skipped) == 1 and "NOT VERIFIED" in skipped[0]


def test_nothing_is_fenced_when_preflight_fails_and_the_id_is_reusable(harness):
    c = harness.cluster
    c.denied.add(("gemini-gateway", "leases", "gemini-gateway"))
    with pytest.raises(ValueError, match="nothing was fenced"):
        harness.freeze()
    assert c.writers()[0] == set(LEGACY_NAMES)
    assert not c.obj("lease", "gemini-gateway")["metadata"]["annotations"].get(gc.DRAIN)
    harness.rollback()
    c.denied.clear()
    harness.complete()
    harness.assert_portable()


def test_nothing_is_fenced_while_the_worker_sleeps(harness):
    c = harness.cluster
    c.obj("node", NODE, ns=None)["status"]["conditions"][0]["status"] = "Unknown"
    with pytest.raises(ValueError, match="did not wake"):
        harness.freeze()
    assert "token" not in harness.state()
    assert c.writers()[0] == set(LEGACY_NAMES)


def test_complete_cutover_and_idempotent_reruns(harness):
    harness.complete()
    harness.assert_portable()
    writes = harness.cluster.writes
    harness.activate()
    assert harness.cluster.writes == writes
    assert [m.split(" ")[0] for m in harness.cluster.handoffs] == ["Legacy", "Portable", "Web"]


def test_heartbeat_races_are_retried(harness):
    harness.cluster.lease_races = 3
    harness.complete()
    harness.assert_portable()


def test_foreign_parked_fence_is_never_replaced(harness):
    annotations = harness.cluster.obj("lease", "gemini-gateway")["metadata"]["annotations"]
    annotations[gc.DRAIN] = "parked:gemini-release:1"
    with pytest.raises(ValueError, match="another operation"):
        harness.freeze()
    assert annotations[gc.DRAIN] == "parked:gemini-release:1"
    assert harness.cluster.writers()[0] == set(LEGACY_NAMES)


def test_finished_pods_do_not_count_as_live(harness):
    for name in ("gemini-sync", "gemini-gateway"):
        harness.cluster.put("pod", name + "-old", {
            "metadata": {"labels": {"app": name}}, "spec": {"containers": [], "volumes": []},
            "status": {"phase": "Failed"}})
    harness.cluster.invariant = lambda: None
    harness.drive(harness.freeze, stop_at_publication=True)
    assert harness.state()["stage"] == "frozen"


@pytest.mark.parametrize("change,match", [
    ({"writerFenceDigest": "9" * 64}, "different writer fence"),
    ({"stageDigest": "9" * 64}, "differs from the reviewed publication"),
    ({"chats": 4}, "Invalid publication record"),
])
def test_wrong_publication_is_refused(harness, change, match):
    harness.drive(harness.freeze, stop_at_publication=True)
    harness.cluster.publication = {**harness.cluster.publication, **change}
    with pytest.raises(ValueError, match=match):
        harness.activate()
    assert harness.state()["stage"] == "frozen"


def test_publication_made_before_the_freeze_is_refused(harness):
    harness.cluster.publish("0" * 64)
    with pytest.raises(ValueError, match="already holds a catalog"):
        harness.freeze()
    assert harness.cluster.writers()[0] == set(LEGACY_NAMES)


def test_missing_mega_handoff_stops_before_web(harness):
    harness.drive(harness.freeze, stop_at_publication=True)
    harness.cluster.report["megaHandoff"] = False
    with pytest.raises(gc.Handoff, match="portableGateway: true"):
        harness.activate()
    harness.cluster.management_apply("gemini-studio-portable")
    with pytest.raises(gc.Handoff, match="MEGA handoff"):
        harness.activate()
    assert harness.cluster.writers() == (set(), set())
    assert "web_started" not in harness.state()


def test_failed_web_start_refences_and_can_roll_back(harness):
    harness.drive(harness.freeze, stop_at_publication=True)
    harness.cluster.web_starts = False
    with pytest.raises(gc.Handoff):
        harness.activate()
    harness.cluster.management_apply("gemini-studio-portable")
    with pytest.raises(ValueError, match="did not become ready"):
        harness.activate()
    assert harness.cluster.obj("lease", "gemini-gateway")["metadata"]["annotations"][gc.DRAIN].startswith(gc.TOKEN)
    harness.drive(harness.rollback)
    harness.assert_legacy()


@pytest.mark.parametrize("stop", ["frozen", "synced", "verified"])
def test_rollback_before_reopening(harness, stop):
    harness.drive(harness.freeze, stop_at_publication=True)
    if stop != "frozen":
        with pytest.raises(gc.Handoff):
            harness.activate()
    if stop == "verified":
        harness.cluster.management_apply("gemini-studio-portable")
        with pytest.raises(gc.Handoff, match="Admit background"):
            harness.activate()
    assert harness.state()["stage"] == stop
    harness.drive(harness.rollback)
    harness.assert_legacy()
    with pytest.raises(ValueError, match="rolled back|rolling back"):
        harness.freeze()


def manifest(harness):
    report = harness.cluster.report
    return {
        "version": 1, "cutoverId": "studio-test", "sinceCatalogGeneration": 5,
        "throughCatalogGeneration": report["generation"], "jobs": report["jobs"],
        "jobEvents": report["jobEvents"], "generationRequests": report["generationRequests"],
        "exportSha256": "e" * 64, "reviewedAt": time.time(), "reviewer": "operator",
        "legacyWillNotContainLaterWrites": True,
    }


def test_rollback_after_reopening_requires_a_covering_export(harness):
    harness.complete()
    harness.cluster.report.update(generation=7, revisions=7)
    writes = harness.cluster.writes
    with pytest.raises(ValueError, match="Nothing was changed"):
        harness.rollback()
    with pytest.raises(ValueError, match="quiesce before"):
        harness.rollback(manifest(harness))
    assert harness.cluster.writes == writes
    harness.cutover().quiesce()
    assert harness.cluster.writers() == (set(), set())
    stale = {**manifest(harness), "throughCatalogGeneration": 6}
    for bad in (stale, {**manifest(harness), "cutoverId": "other"},
                {**manifest(harness), "reviewedAt": time.time() - 90000}):
        with pytest.raises(ValueError, match="export"):
            harness.rollback(bad)
        assert harness.cluster.writers() == (set(), set())
    export = manifest(harness)
    harness.drive(lambda: harness.rollback(export))
    harness.assert_legacy()


def interrupted_writes(tmp_path_factory, monkeypatch, scenario, after, backup="on"):
    """Interrupt at write 1, 2, 3 ... until the scenario finishes uninterrupted."""
    index = 1
    while True:
        with monkeypatch.context() as patch:
            harness = Harness(tmp_path_factory.mktemp("run"), patch, backup).prepare()
            c = harness.cluster
            c.fail_after = after
            check = scenario(harness, lambda: setattr(c, "fail_at", c.writes + index))
            reached = c.fail_at is None
            check()
        if not reached:
            return index - 1
        index += 1


@pytest.mark.parametrize("after", [False, True], ids=["before-write", "after-write"])
def test_interrupted_cutover_resumes(tmp_path_factory, monkeypatch, after):
    def scenario(harness, arm):
        arm()
        harness.complete()
        return harness.assert_portable

    assert interrupted_writes(tmp_path_factory, monkeypatch, scenario, after) > 25


@pytest.mark.parametrize("after", [False, True], ids=["before-write", "after-write"])
def test_interrupted_cutover_can_roll_back(tmp_path_factory, monkeypatch, after):
    """Abandon the cutover at every write before reopening and return to legacy."""
    index = 1
    while True:
        with monkeypatch.context() as patch:
            harness = Harness(tmp_path_factory.mktemp("run"), patch).prepare()
            c = harness.cluster
            c.fail_after, c.fail_at = after, c.writes + index
            try:
                for operation in (harness.freeze, harness.activate, harness.activate,
                                  harness.activate, harness.activate):
                    try:
                        operation()
                    except gc.Handoff as waiting:
                        harness.operator(str(waiting))
                return_complete = True
            except Interrupted:
                return_complete = False
            c.fail_at = None
            state = harness.state()
            if return_complete:
                return
            if state and not state.get("reopened"):
                harness.drive(harness.rollback)
                if "token" in state:
                    harness.assert_legacy()
                else:
                    assert c.writers()[0] == set(LEGACY_NAMES)
            elif state:
                harness.drive(harness.activate)
                harness.assert_portable()
        index += 1


@pytest.mark.parametrize("after", [False, True], ids=["before-write", "after-write"])
def test_interrupted_rollback_resumes(tmp_path_factory, monkeypatch, after):
    def scenario(harness, arm):
        harness.drive(harness.freeze, stop_at_publication=True)
        with pytest.raises(gc.Handoff):
            harness.activate()
        harness.cluster.management_apply("gemini-studio-portable")
        with pytest.raises(gc.Handoff):
            harness.activate()
        arm()
        harness.drive(harness.rollback)
        return harness.assert_legacy

    assert interrupted_writes(tmp_path_factory, monkeypatch, scenario, after) > 10


@pytest.mark.parametrize("after", [False, True], ids=["before-write", "after-write"])
def test_interrupted_exported_rollback_resumes(tmp_path_factory, monkeypatch, after):
    def scenario(harness, arm):
        harness.complete()
        harness.cluster.report.update(generation=6, revisions=6)
        arm()
        harness.drive(lambda: harness.cutover().quiesce())
        export = manifest(harness)
        harness.drive(lambda: harness.rollback(export))
        return harness.assert_legacy

    assert interrupted_writes(tmp_path_factory, monkeypatch, scenario, after) > 15


def test_probe_is_read_only_and_cleans_up(harness, monkeypatch):
    c = harness.cluster
    created = {}

    def kube(*args, ns=NS, obj=None):
        if args[0] == "create":
            created[obj["kind"]] = obj
            return {"metadata": {"uid": "u-" + obj["kind"]}}
        return {"metadata": {"uid": "u-Pod"}, "status": {"phase": "Succeeded"}}

    cutover = harness.cutover()
    deleted = []
    cutover._kube = kube
    cutover.get = lambda kind, name, ns=NS: {"metadata": {"uid": "u-" + kind}}
    cutover.run = lambda *a, **k: json.dumps(c.report).encode() if "logs" in a else deleted.append(a)
    assert checks.database_probe(cutover, PINS["web"]) == c.report
    assert len(deleted) == 2
    pod = created["Pod"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    script = pod["containers"][0]["command"][2]
    assert "BEGIN TRANSACTION READ ONLY" in script and "client.query(QUERY)" not in script
    assert not any(word in checks.PROBE_QUERY.upper() for word in ("INSERT", "UPDATE ", "DELETE"))


def test_prepare_leaves_reserved_studio_alone(tmp_path, monkeypatch):
    values = tmp_path / "gemini-values.yaml"
    values.write_text("portable: true\n")
    monkeypatch.setattr(ar, "gemini_values", lambda: values)
    with pytest.raises(ValueError, match="separately protected cutover"):
        ar.cutover_owns_studio()
    switch = tmp_path / "gemini-cutover.yaml"
    switch.write_text("enabled: false\n")
    with pytest.raises(ValueError, match="separately protected cutover"):
        ar.cutover_owns_studio()
    switch.write_text("enabled: true\n")
    assert ar.cutover_owns_studio()
    values.write_text("portable: false\n")
    assert not ar.cutover_owns_studio()
    assert ar.portable_studio_paths(["apps/platform/gemini-studio"])
    assert not ar.portable_studio_paths(["charts/homelab-llm-chat/values.yaml"])


@pytest.mark.parametrize("stage,paths,announced", [
    (None, "charts/homelab-gemini-studio/values.yaml", False),
    ("frozen", "config/environments/kubernetes/homelab/gemini-values.yaml", False),
    ("complete", "charts/homelab-llm-chat/values.yaml", False),
    ("complete", "apps/platform/gemini-studio", True),
])
def test_prepare_never_synchronizes_reserved_studio(tmp_path, monkeypatch, capsys, stage, paths, announced):
    monkeypatch.setattr(ar, "transferred", lambda: ["gemini"])
    monkeypatch.setattr(ar, "cutover_owns_studio", lambda: True)
    monkeypatch.setattr(ar, "check_release_hold", lambda *a: None)
    for key, value in (("GITHUB_ACTIONS", "true"), ("GITHUB_REPOSITORY", ar.REPO),
                       ("GITHUB_SHA", SHA), ("GITHUB_RUN_ID", "1")):
        monkeypatch.setenv(key, value)
    (tmp_path / "power-hold.json").write_text("{}")
    monkeypatch.setattr(ar, "run", lambda *a, **k: SHA.encode() if "rev-parse" in a else paths.encode())
    pods = [{"metadata": {"labels": {"app.kubernetes.io/name": name}},
             "spec": {"nodeName": "talos-cp-01"},
             "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]}}
            for name in ("argocd-application-controller", "argocd-server",
                         "argocd-redis", "argocd-repo-server")]

    def kube(*args, **kwargs):
        if "pods" in args:
            return {"items": pods}
        assert args[:3] == ("get", "configmap", "gemini-portable-cutover"), args
        return {"data": {"state": json.dumps({"stage": stage})}} if stage else None

    monkeypatch.setattr(ar, "kube", kube)
    assert ar.prepare(tmp_path, [], {}) == []
    assert ("operation=update" in capsys.readouterr().err) is announced


def test_derived_background_results_do_not_block_rollback_before_reopening(harness):
    harness.drive(harness.freeze, stop_at_publication=True)
    with pytest.raises(gc.Handoff):
        harness.activate()
    harness.cluster.management_apply("gemini-studio-portable")
    with pytest.raises(gc.Handoff) as waiting:
        harness.activate()
    harness.operator(str(waiting.value))
    harness.cluster.report["generationRequests"] = 1
    with pytest.raises(ValueError, match="Nothing was changed"):
        harness.rollback()
    harness.cluster.report["generationRequests"] = 0
    harness.drive(harness.rollback)
    harness.assert_legacy()


def test_quiesced_cutover_can_return_to_portable(harness):
    harness.complete()
    harness.cutover().quiesce()
    assert harness.cluster.writers() == (set(), set())
    harness.drive(harness.activate)
    harness.assert_portable()
    assert not harness.cluster.obj("cronjob", "gemini-dispatcher", ns=CONTROL)["spec"]["suspend"]


# Releases after the cutover.

def merge_release(harness, digit="7"):
    """A reviewed merge: new source, four new images and a new main revision."""
    c = harness.cluster
    source, c.head = digit * 40, digit * 39 + "e"
    pins = {role: IMAGE + digit + str(n) * 63 for n, role in enumerate(PINS)}
    values = yaml.safe_load(c.values.read_text())
    values["portableRelease"].update(images=pins, sourceRevision=source)
    c.values.write_text(yaml.safe_dump(values))
    c.gitlink = harness.artifacts["sourceRevision"] = source
    harness.environment["GITHUB_SHA"] = c.head
    for role, pin in pins.items():
        harness.artifacts["roles"][role] = dict.fromkeys(
            harness.artifacts["roles"][role], pin.split("@")[1])
    return pins


def dispatch_update(harness):
    try:
        harness.cutover().update(artifacts=harness.artifacts, token="token")
    except gc.Handoff as waiting:
        if "already started" not in str(waiting):
            raise
        harness.activate()


def assert_runs(harness, pins):
    harness.assert_portable()
    for name, role in gc.portable.DEPLOYMENTS.items():
        (container,) = harness.cluster.obj(
            "deployment", name)["spec"]["template"]["spec"]["containers"]
        assert container["image"] == pins[role]
    assert not harness.cluster.obj("cronjob", "gemini-dispatcher", ns=CONTROL)["spec"]["suspend"]


def test_update_moves_portable_studio_to_the_merged_release(harness):
    harness.complete()
    assert "none" in harness.cutover().status()["next"]
    pins = merge_release(harness)
    assert "operation=update" in harness.cutover().status()["next"]
    harness.drive(lambda: dispatch_update(harness))
    assert_runs(harness, pins)
    assert harness.state()["images"] == pins
    writes = harness.cluster.writes
    harness.cutover().update(artifacts=harness.artifacts, token="token")
    assert harness.cluster.writes == writes


def test_update_survives_an_interruption_at_every_write(harness):
    harness.complete()
    c = harness.cluster
    for step in range(1, 60):
        pins = merge_release(harness, "789"[step % 3])
        before = c.writes
        c.fail_at = before + step
        harness.drive(lambda: dispatch_update(harness))
        assert_runs(harness, pins)
        if c.fail_at is not None:
            c.fail_at = None
            break
    else:
        raise AssertionError("never ran without an interruption")
    assert step > 10


def test_update_replaces_a_release_that_does_not_start(harness):
    harness.complete()
    merge_release(harness)
    broken = harness.cutover()
    broken.demand_web = lambda: False
    with pytest.raises(ValueError, match="did not become ready"):
        broken.update(artifacts=harness.artifacts, token="token")
    assert harness.cluster.obj("service", "gemini-gateway")["spec"]["selector"] == gc.CLOSED
    pins = merge_release(harness, "8")
    harness.drive(lambda: dispatch_update(harness))
    assert_runs(harness, pins)


def test_update_refuses_before_closing_studio(harness):
    with pytest.raises(ValueError, match="No cutover exists"):
        harness.cutover().update(artifacts=harness.artifacts, token="token")
    harness.drive(harness.freeze, stop_at_publication=True)
    merge_release(harness)
    with pytest.raises(ValueError, match="Only a finished cutover"):
        harness.cutover().update(artifacts=harness.artifacts, token="token")


def test_update_checks_the_build_receipt_while_studio_serves(harness):
    harness.complete()
    merge_release(harness)
    writes = harness.cluster.writes
    for artifacts in (None, {**harness.artifacts, "sourceRevision": SOURCE}):
        with pytest.raises(ValueError):
            harness.cutover().update(artifacts=artifacts, token="token")
    assert harness.cluster.writes == writes
    assert harness.cluster.obj("service", "gemini-gateway")["spec"]["selector"] == gc.OPEN


# Legacy full backup.

def lease_annotations(harness):
    return harness.cluster.obj("lease", "gemini-gateway")["metadata"]["annotations"]


def test_freeze_waits_out_a_capture_then_stops_the_monitor(harness):
    c = harness.cluster
    c.capture = (600, True)
    started = c.clock()
    harness.drive(harness.freeze, stop_at_publication=True)
    assert c.clock() - started >= 600
    assert c.writers() == (set(), set()) and c.monitor_replicas() == 0
    record = harness.state()["backup"]
    assert record["replicas"] == 1 and record["template"]["containers"][0]["name"] == "monitor"
    assert {key: value[0] for key, value in record["objects"].items()} == {
        f"{kind}/{name}": c.obj(kind.lower(), name)["metadata"]["uid"]
        for kind, name in ar.BACKUP_RESOURCES}
    log = c.log
    assert log.index("patch deployment " + MONITOR) > log.index("patch deployment gemini-studio")


@pytest.mark.parametrize("capture,match", [
    ((600, False), "no fresh first-capture progress"),
    ((1000, True), "did not acknowledge"),
])
def test_stalled_or_endless_capture_keeps_the_fence(harness, capture, match):
    c = harness.cluster
    c.capture = capture
    started = c.clock()
    with pytest.raises(ValueError, match=match):
        harness.freeze()
    assert 180 <= c.clock() - started < 1000
    assert lease_annotations(harness)[gc.DRAIN].startswith(gc.TOKEN)
    assert harness.state()["stage"] == "fencing"
    assert c.writers()[0] == set(LEGACY_NAMES) and c.monitor_replicas() == 1
    c.capture = None
    harness.drive(harness.rollback)
    harness.assert_legacy()


@pytest.mark.parametrize("backup", ["off", "retained"])
def test_capture_is_not_allowed_without_full_backup(tmp_path, monkeypatch, backup):
    harness = Harness(tmp_path, monkeypatch, backup).prepare()
    harness.cluster.capture = (600, True)
    with pytest.raises(ValueError, match="did not acknowledge"):
        harness.freeze()
    assert harness.state()["full_backup"] is False


def test_final_rollback_drain_allows_the_restored_capture(harness):
    c = harness.cluster
    harness.drive(harness.freeze, stop_at_publication=True)
    c.capture, c.captures = (600, True), {}
    harness.drive(harness.rollback)
    assert c.captures
    harness.assert_legacy()


@pytest.mark.parametrize("backup", ["off", "retained"])
def test_cutover_and_rollback_without_full_backup(tmp_path, monkeypatch, backup):
    harness = Harness(tmp_path, monkeypatch, backup).prepare()
    harness.complete()
    harness.assert_portable()
    assert bool(harness.state()["backup"]) == (backup == "retained")
    harness.cutover().quiesce()
    export = manifest(harness)
    harness.drive(lambda: harness.rollback(export))
    harness.assert_legacy()


@pytest.mark.parametrize("stop", ["frozen", "synced"])
@pytest.mark.parametrize("backup", ["on", "off", "retained"])
@pytest.mark.parametrize("after", [False, True], ids=["before-write", "after-write"])
def test_interrupted_early_rollback_resumes(tmp_path_factory, monkeypatch, stop, backup, after):
    def scenario(harness, arm):
        harness.drive(harness.freeze, stop_at_publication=True)
        if stop == "synced":
            with pytest.raises(gc.Handoff):
                harness.activate()
        assert harness.state()["stage"] == stop
        arm()
        harness.drive(harness.rollback)
        return harness.assert_legacy

    assert interrupted_writes(tmp_path_factory, monkeypatch, scenario, after, backup) > 10


def test_retained_objects_await_pruning_after_the_portable_sync(harness):
    harness.complete()
    c = harness.cluster
    app = c.obj("applications.argoproj.io", "homelab-gemini-studio", ns="argocd")
    c.refresh(app)
    pruning = {(r["kind"], r["name"]) for r in app["status"]["resources"] if r.get("requiresPruning")}
    assert set(ar.BACKUP_RESOURCES) <= pruning
    assert ar.healthy(app, SHA)
    for kind, name in RETAINED:
        annotations = c.obj(kind, name)["metadata"]["annotations"]
        assert annotations["argocd.argoproj.io/compare-options"] == "IgnoreExtraneous"
        assert annotations["argocd.argoproj.io/sync-options"] == "Prune=false,Delete=false"


def test_portable_sync_accepts_no_other_drift(harness):
    harness.drive(harness.freeze, stop_at_publication=True)
    harness.cluster.put("service", "gemini-stray", {
        "apiVersion": "v1", "kind": "Service", "spec": {},
        "metadata": {"annotations": {ar.TRACKING: "homelab-gemini-studio:/Service:x/stray"}}})
    with pytest.raises(ValueError, match="Timed out waiting for the pinned revision"):
        harness.activate()
    assert harness.state()["stage"] == "syncing"


def replace_uid(c, kind, name):
    c.obj(kind, name)["metadata"]["uid"] = "replaced"


def change_config(c, kind, name):
    c.obj(kind, name)["data"]["recovery-config.json"] = "{}"


def change_monitor(c, kind, name):
    c.obj(kind, name)["spec"]["template"]["spec"]["containers"][0]["image"] = PINS["web"]


def start_monitor(c, kind, name):
    c.obj(kind, name)["spec"]["replicas"] = 1


@pytest.mark.parametrize("change,key,match", [
    (replace_uid, ("deployment", MONITOR), "Retained backup object changed"),
    (replace_uid, ("service", MONITOR), "Retained backup object changed"),
    (change_config, ("configmap", "gemini-full-backup"), "Retained backup object changed"),
    (change_monitor, ("deployment", MONITOR), "recorded template"),
    (start_monitor, ("deployment", MONITOR), "Stop the backup monitor"),
])
def test_changed_backup_identity_is_refused(harness, change, key, match):
    harness.drive(harness.freeze, stop_at_publication=True)
    c = harness.cluster
    change(c, *key)
    writes = c.writes
    with pytest.raises(ValueError, match=match):
        harness.activate()
    assert harness.state()["stage"] == "frozen"
    assert not any(line.startswith("argo sync") for line in c.log)
    assert c.writes - writes <= 1  # the maintenance hold only


@pytest.mark.parametrize("break_it", [
    lambda c: c.obj("service", MONITOR)["metadata"]["annotations"].update(
        {ar.TRACKING: "other:/Service:homelab-services/" + MONITOR}),
    lambda c: c.obj("deployment", MONITOR)["metadata"].update(ownerReferences=[{"uid": "x"}]),
    lambda c: c.objects.pop((NS, "networkpolicy", MONITOR)),
])
def test_foreign_or_partial_backup_objects_fence_nothing(harness, break_it):
    c = harness.cluster
    break_it(c)
    c.invariant = lambda: None
    with pytest.raises(ValueError, match="nothing was fenced"):
        harness.freeze()
    assert not lease_annotations(harness).get(gc.DRAIN)
    assert c.writers()[0] == set(LEGACY_NAMES) and c.monitor_replicas() == 1


def test_preflight_refuses_portable_values_with_full_backup(harness, tmp_path):
    values = yaml.safe_load(harness.cluster.values.read_text())
    assert values["fullBackup"]["enabled"] is values["fullBackup"]["incremental"] is False
    bad = tmp_path / "bad.yaml"
    bad.write_text(yaml.safe_dump({**values, "fullBackup": FULL_BACKUP}))
    failures = checks.failures(checks.preflight(
        harness.cutover(), values_path=bad, artifacts=harness.artifacts))
    assert len(failures) == 1 and "still enable full backup" in failures[0]


def test_preflight_checks_what_a_backup_rollback_needs(harness):
    c = harness.cluster
    c.denied |= {("argocd-application-controller", "services", MONITOR),
                 ("secret", "gemini-backup-writer", "tls.key")}
    failures = checks.failures(checks.preflight(
        harness.cutover(), values_path=c.values, artifacts=harness.artifacts))
    assert len(failures) == 1 and failures[0].startswith("retained backup objects")
    c.denied = {("secret", "gemini-backup-writer", "tls.key")}
    failures = checks.failures(checks.preflight(
        harness.cutover(), values_path=c.values, artifacts=harness.artifacts))
    assert failures == ["retained backup objects: gemini-backup-writer is missing keys tls.key"]
