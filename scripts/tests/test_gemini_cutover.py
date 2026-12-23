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
        self.now += seconds


class Cluster:
    def __init__(self, directory, clock):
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
        values = yaml.safe_load(ar.gemini_values().read_text())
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
        for (kind, name), obj in legacy.items():
            group = obj["apiVersion"].rsplit("/", 1)[0] if "/" in obj["apiVersion"] else ""
            obj["metadata"].setdefault("annotations", {})[ar.TRACKING] = (
                f"homelab-gemini-studio:{group}/{kind}:{NS}/{name}")
            if kind == "PersistentVolumeClaim":
                kind = "pvc"
                obj["spec"]["volumeName"] = "pv-" + name
                obj["status"] = {"phase": "Bound"}
            self.put(kind.lower(), name, obj)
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
            "enabled": True, "templateUID": config["metadata"]["uid"], "studioRevision": SOURCE,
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
        annotations.update({
            gc.legacy.ACTIVE: "0", gc.legacy.ACK: token,
            gc.legacy.STATUS: json.dumps({"at": now, "drained": token, "runs": 0,
                                          "pending": 0, "background": 0}),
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
        for (kind, name), want in docs.items():
            kind = "pvc" if kind == "PersistentVolumeClaim" else kind.lower()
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
            if ns != NS or kind != "pod" or name.startswith("gemini-gateway"):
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

    def write(self, description, apply):
        self.writes += 1
        self.log.append(description)
        failing = self.writes == self.fail_at
        if failing and not self.fail_after:
            raise Interrupted(description)
        result = apply()
        self.settle()
        self.invariant()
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
            return copy.deepcopy(found)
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
        return {"items": [
            copy.deepcopy(o) for (n, k, _), o in self.objects.items()
            if k == kind and ("-A" in args or n == ns)
            and (not label or o["metadata"].get("labels", {}).get(label[0]) == label[1])
        ]}

    def run(self, *args, data=None, env=None):
        if args[0] == "git":
            if "rev-parse" in args:
                return SHA.encode()
            if "ls-tree" in args:
                return f"160000 commit {SOURCE}\tapps/platform/gemini-studio".encode()
            return b""
        assert args[0] == "kubectl", args
        words = [a for a in args[1:] if not a.startswith("--request-timeout")]
        namespace, words = words[1], words[2:]
        if words[0] == "get":
            kind, name = words[1], words[2]
            table = {**checks.PORTABLE_SECRETS, **checks.ROLLBACK_SECRETS}
            keys = (table[namespace, name] if kind == "secret" else checks.CONFIGMAPS[name])
            return "\n".join(keys - {k for u, r, k in self.denied if u == "secret" and r == name}).encode()
        if "--dry-run=server" in words:
            user = next(a for a in words if a.startswith("--as=")).split(":")[-1]
            if ("dry-run", user, None) in self.denied:
                raise ValueError("admission denied")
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
    def __init__(self, directory, monkeypatch):
        clock = Clock()
        monkeypatch.setattr(time, "time", clock)
        monkeypatch.setattr(time, "monotonic", clock)
        monkeypatch.setattr(time, "sleep", clock.sleep)
        monkeypatch.setattr(ar, "render_source", cached_render)
        self.cluster = c = Cluster(directory, clock)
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
        assert c.obj("service", "gemini-gateway")["spec"]["selector"] == gc.OPEN
        self.assert_released()

    def assert_legacy(self):
        c = self.cluster
        assert self.state()["stage"] == "rolled-back"
        assert c.writers() == (set(LEGACY_NAMES), set())
        assert c.obj("service", "gemini-gateway")["spec"]["selector"] == gc.OPEN
        assert not c.obj("lease", "gemini-gateway")["metadata"]["annotations"].get(gc.DRAIN)
        self.assert_released()

    def assert_released(self):
        holds = [o for (n, k, _), o in self.cluster.objects.items() if n == CONTROL and k == "lease"]
        assert all(o["metadata"]["labels"]["homelab.tfdraw.dev/power-hold"] == "false" for o in holds)


@pytest.fixture
def harness(tmp_path, monkeypatch):
    return Harness(tmp_path, monkeypatch).prepare()


def test_switch_is_disabled_and_refuses_every_mutation(harness):
    committed = yaml.safe_load(
        (ROOT / "config/environments/kubernetes/homelab/gemini-cutover.yaml").read_text())
    assert committed == {"enabled": False, "id": "", "portableGateway": False}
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


def test_preflight_passes_and_flags_unrun_database_probe(harness):
    results = checks.preflight(
        harness.cutover(), values_path=harness.cluster.values,
        artifacts=harness.artifacts, token="token")
    assert checks.failures(results) == []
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


def interrupted_writes(tmp_path_factory, monkeypatch, scenario, after):
    """Interrupt at write 1, 2, 3 ... until the scenario finishes uninterrupted."""
    index = 1
    while True:
        with monkeypatch.context() as patch:
            harness = Harness(tmp_path_factory.mktemp("run"), patch).prepare()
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


@pytest.mark.parametrize("stage,paths,refused", [
    (None, "charts/homelab-gemini-studio/values.yaml", False),
    ("frozen", "config/environments/kubernetes/homelab/gemini-values.yaml", False),
    ("complete", "charts/homelab-llm-chat/values.yaml", False),
    ("complete", "apps/platform/gemini-studio", True),
])
def test_prepare_never_synchronizes_reserved_studio(tmp_path, monkeypatch, stage, paths, refused):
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
    if refused:
        with pytest.raises(ValueError, match="would not be deployed"):
            ar.prepare(tmp_path, [], {})
    else:
        assert ar.prepare(tmp_path, [], {}) == []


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
