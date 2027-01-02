#!/usr/bin/env python3
"""Protected, resumable cutover of Gemini Studio between legacy and portable mode.

Every operation re-observes the cluster before it acts. The state ConfigMap only
records what was observed or what is about to be attempted, so a rerun resumes.
"""

import argparse
import hashlib
import json
import os
import re
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

import yaml

import argocd_release as ar
import gemini_cutover_checks as checks
import gemini_legacy_release as legacy
import gemini_portable_release as portable
from main_cluster_guard import PHYSICAL

NS = ar.NS
CONTROL = "homelab-platform"
STATE = "gemini-portable-cutover"
GATEWAY = legacy.GATEWAY
CLOSED = legacy.CLOSED
OPEN = legacy.OPEN
DRAIN = legacy.DRAIN
TOKEN = "parked:gemini-cutover:"
SWITCH = ar.ROOT / "config/environments/kubernetes/homelab/gemini-cutover.yaml"
PORTABLE_WEB = ("gemini-studio", "gemini-generation", "gemini-sync-owner")
LEGACY_WRITERS = ("gemini-sync", "gemini-compression", "gemini-studio")
OWNER = "homelab.tfdraw.dev/gemini-studio-owner"
HOSTNAME = "kubernetes.io/hostname"
DISPATCHER = "gemini-dispatcher"
PRODUCER = "homelab.tfdraw.dev/producer=gemini-dispatcher"
# Template metadata the coordinator and Kueue add to portable Deployments.
RUNTIME_ANNOTATIONS = (
    "homelab.tfdraw.dev/gemini-owner-generation",
    "homelab.tfdraw.dev/gemini-previous-generation",
    "kueue.x-k8s.io/pod-suspending-parent",
)
FORWARD = (
    "holding", "fencing", "drained", "frozen", "publication-verified", "syncing",
    "synced", "web-starting", "web-ready", "verified", "background-ready",
    "reopening", "complete",
)
BACKWARD = ("quiescing", "quiesced", "restoring", "reopening-legacy", "rolled-back")


class Handoff(Exception):
    """A step another person or protected workflow must perform. Not success."""


def require(condition, message):
    if not condition:
        raise ValueError(message)


def rank(stage):
    return FORWARD.index(stage) if stage in FORWARD else -1


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def live_pods(pods):
    """Succeeded and Failed Pods left by control-plane restarts serve nothing."""
    return [
        p for p in pods
        if p.get("status", {}).get("phase") not in ("Succeeded", "Failed")
    ]


def load_switch(path=None):
    value = yaml.safe_load((path or SWITCH).read_text())
    require(
        set(value) == {"enabled", "id", "portableGateway"}
        and all(type(value[k]) is bool for k in ("enabled", "portableGateway"))
        and (value["enabled"] or not value["portableGateway"]),
        "Invalid cutover switch",
    )
    if value["enabled"]:
        require(
            isinstance(value["id"], str)
            and re.fullmatch(r"[a-z0-9][a-z0-9-]{3,30}", value["id"]),
            "An enabled cutover needs a fresh reviewed id",
        )
    return value


class Cutover:
    def __init__(self, *, kube=None, run=None, api=None, probe=None, database=None,
                 sleep=time.sleep, clock=time.time, environment=None):
        self._kube = kube or ar.kube
        self.run = run or ar.run
        self.api = api or ar.api
        self.web_probe = probe or ar.studio_web_probe
        self.database = database or (lambda image: checks.database_probe(self, image))
        self.sleep = sleep
        self.clock = clock
        self.env = os.environ if environment is None else environment
        self.state = None

    # Cluster access.

    def kube(self, *args, **kwargs):
        result = self._kube(*args, **kwargs)
        # The shared gateway helpers must not count finished gateway Pods.
        if args == ("get", "pods", "-l", "app=" + GATEWAY):
            result = {**result, "items": live_pods(result["items"])}
        return result

    def get(self, kind, name, ns=NS):
        return self.kube("get", kind, name, "--ignore-not-found", ns=ns)

    def pods(self, app):
        return live_pods(self.kube("get", "pods", "-l", "app=" + app)["items"])

    def patch(self, kind, obj, operations, ns=NS):
        """JSON patch that fails if the object was replaced or changed."""
        meta = obj["metadata"]
        return self.kube(
            "patch", kind, meta["name"], "--type=json", "-p",
            json.dumps([
                {"op": "test", "path": "/metadata/uid", "value": meta["uid"]},
                {"op": "test", "path": "/metadata/resourceVersion",
                 "value": meta["resourceVersion"]},
                *operations,
            ]),
            ns=ns,
        )

    def wait(self, condition, message, timeout=600, interval=5):
        deadline = self.clock() + timeout
        while True:
            value = condition()
            if value:
                return value
            require(self.clock() < deadline, message)
            self.sleep(interval)

    # State.

    def load(self):
        obj = self.get("configmap", STATE, ns=CONTROL)
        self.state = json.loads(obj["data"]["state"]) if obj else None
        return self.state

    def save(self, stage=None, **values):
        obj = self.get("configmap", STATE, ns=CONTROL)
        stored = json.loads(obj["data"]["state"]) if obj else None
        require(
            stored is None or stored["sequence"] == self.state["sequence"],
            "Another cutover operation changed the state; rerun status",
        )
        self.state.update(values)
        if stage:
            self.state["stage"] = stage
            self.state["history"].append([stage, int(self.clock())])
        self.state["sequence"] += 1
        data = {"state": json.dumps(self.state, sort_keys=True)}
        if obj:
            self.patch("configmap", obj, [{"op": "replace", "path": "/data", "value": data}], ns=CONTROL)
        else:
            self.kube("create", "-f", "-", ns=CONTROL, obj={
                "apiVersion": "v1", "kind": "ConfigMap",
                "metadata": {"name": STATE, "namespace": CONTROL}, "data": data,
            })
        print("Gemini cutover state: " + self.state["stage"], file=sys.stderr, flush=True)

    # Authorization.

    def revision(self):
        return self.run("git", "-C", str(ar.ROOT), "rev-parse", "HEAD").decode().strip()

    def authorize(self):
        switch = load_switch()
        require(switch["enabled"], "Production cutover is disabled by " + SWITCH.name)
        sha = self.env.get("GITHUB_SHA", "")
        require(
            self.env.get("GITHUB_ACTIONS") == "true"
            and self.env.get("GITHUB_REPOSITORY") == ar.REPO
            and self.env.get("GITHUB_REF") == "refs/heads/main"
            and re.fullmatch("[0-9a-f]{40}", sha)
            and self.revision() == sha,
            "Only the protected workflow on main can change the cluster",
        )
        return switch

    def resume(self, switch):
        state = self.load()
        require(state, "No cutover exists; start with freeze")
        require(state["id"] == switch["id"], "The cluster state belongs to another cutover id")
        return state

    # Maintenance hold.

    def hold_name(self):
        return "host-hold-gemini-" + self.state["id"]

    def hold(self):
        """Keep both workers awake. A plain hold leaves placement usable.

        The coordinator refuses passes while the gateway policy and the
        Deployments disagree, so neither worker may need waking then.
        """
        name = self.hold_name()
        lease = self.get("lease", name, ns=CONTROL)
        holder = "gemini-cutover-" + self.state["id"]
        if not lease:
            self.kube("create", "-f", "-", ns=CONTROL, obj={
                "apiVersion": "coordination.k8s.io/v1", "kind": "Lease",
                "metadata": {
                    "name": name, "namespace": CONTROL,
                    "labels": {"homelab.tfdraw.dev/power-hold": "true"},
                    "annotations": {"homelab.tfdraw.dev/hosts": ",".join(sorted(PHYSICAL))},
                },
                "spec": {"holderIdentity": holder},
            })
        else:
            require(lease["spec"].get("holderIdentity") == holder, "Foreign maintenance hold")
            if lease["metadata"]["labels"].get("homelab.tfdraw.dev/power-hold") != "true":
                self.patch("lease", lease, [{
                    "op": "replace",
                    "path": "/metadata/labels/homelab.tfdraw.dev~1power-hold",
                    "value": "true",
                }], ns=CONTROL)
        for node, _ in PHYSICAL.values():
            self.wait(
                lambda node=node: checks.node_ready(self.get("node", node)),
                f"{node} did not wake; the hold {name} is retained",
                timeout=1200, interval=10,
            )

    def release_hold(self):
        lease = self.get("lease", self.hold_name(), ns=CONTROL)
        if lease and lease["metadata"]["labels"].get("homelab.tfdraw.dev/power-hold") == "true":
            self.patch("lease", lease, [{
                "op": "replace",
                "path": "/metadata/labels/homelab.tfdraw.dev~1power-hold",
                "value": "false",
            }], ns=CONTROL)

    # Gateway.

    def set_drain(self, value):
        """Change the fence, re-reading when only the heartbeat moved.

        Another release's parked fence is never replaced. Clearing only removes
        our own fence, so a coordinator drain token is left to the coordinator.
        """
        path = "/metadata/annotations/" + DRAIN.replace("/", "~1")
        rejected = None
        for attempt in range(legacy.LEASE_ATTEMPTS):
            lease, _, _ = legacy.observe(self.kube)
            current = (lease["metadata"].get("annotations") or {}).get(DRAIN) or ""
            ours = self.state["token"]
            if current == value or (not value and current != ours):
                require(
                    not current.startswith("parked:") or current == ours,
                    "Gemini gateway carries another operation's fence",
                )
                return
            require(
                not current.startswith("parked:") or current == ours,
                "Gemini gateway carries another operation's fence",
            )
            try:
                legacy.patch_lease(self.kube, lease, [
                    {"op": "add", "path": path, "value": value}
                ], rejected)
                return
            except legacy.LeaseVersionConflict as error:
                if attempt == legacy.LEASE_ATTEMPTS - 1:
                    raise
                rejected = error.version

    def close_route(self):
        service = self.kube("get", "service", GATEWAY)
        selector = service["spec"]["selector"]
        if selector != CLOSED:
            # A management release can merge the open selector into a closed one.
            require(
                selector == OPEN or selector == {**OPEN, **CLOSED},
                "Unexpected Gemini gateway selector",
            )
            self.patch("service", service, [
                {"op": "replace", "path": "/spec/selector", "value": CLOSED}
            ])
        self.wait(
            lambda: not legacy.serving_endpoints(self.kube, GATEWAY),
            "Gemini gateway endpoints did not clear", timeout=60, interval=2,
        )

    def ingress_closed(self):
        service = self.kube("get", "service", GATEWAY)
        require(
            service["spec"]["selector"] == CLOSED
            and not legacy.serving_endpoints(self.kube, GATEWAY),
            "Gemini ingress must remain closed",
        )

    def fence_identity(self):
        lease, service, owner = legacy.observe(self.kube)
        return {
            "identity": legacy.identity(lease, service, owner),
            "token": self.state["token"], "issued": self.state["fenced_at"],
        }

    def wait_drained(self, selector, *, capture=False):
        """capture allows a legacy full backup drain, bounded as in an ordinary release."""
        legacy.wait_drained(self.kube, self.fence_identity(), selector, allow_capture=capture)

    def open_route(self):
        service = self.kube("get", "service", GATEWAY)
        require(
            service["spec"]["selector"] in (CLOSED, OPEN),
            "Unexpected Gemini gateway selector",
        )
        if service["spec"]["selector"] == CLOSED:
            self.patch("service", service, [
                {"op": "replace", "path": "/spec/selector", "value": OPEN}
            ])

        def serving():
            _, _, owner = legacy.observe(self.kube)
            return legacy.serving_endpoints(self.kube, GATEWAY) == [owner]

        self.wait(serving, "Gemini gateway endpoints did not return", timeout=60, interval=2)

    def gateway_exec(self, code):
        _, _, owner = legacy.observe(self.kube)
        output = self.run(
            "kubectl", "-n", NS, "--request-timeout=60s", "exec", owner[0],
            "--", "python", "-c", code,
        )
        return json.loads(output)

    def gateway_policy(self):
        dep = self.kube("get", "deployment", GATEWAY)
        env = {
            e["name"]: e.get("value")
            for e in dep["spec"]["template"]["spec"]["containers"][0]["env"]
        }
        status = dep.get("status", {})
        rolled = (
            status.get("observedGeneration", 0) >= dep["metadata"].get("generation", 0)
            and status.get("readyReplicas") == status.get("replicas") == 1
            and status.get("updatedReplicas") == 1
        )
        return env.get("ACTIVITY_POLICY") if rolled else None

    # Writers.

    def scale(self, name, replicas):
        dep = self.kube("get", "deployment", name)
        if dep["spec"]["replicas"] != replicas:
            self.patch("deployment", dep, [
                {"op": "replace", "path": "/spec/replicas", "value": replicas}
            ])

    def stop(self, name, app=None):
        dep = self.get("deployment", name)
        if dep:
            self.scale(name, 0)
        self.wait(
            lambda: not self.pods(app or name),
            f"Pods of {name} did not stop", timeout=600,
        )

    def legacy_stopped(self):
        """Observe, never assume, that no legacy writer can run."""
        for name in ("gemini-sync", "gemini-compression"):
            dep = self.kube("get", "deployment", name)
            require(
                dep["spec"]["replicas"] == 0 and not dep.get("status", {}).get("replicas"),
                f"Legacy writer {name} is not stopped",
            )
            require(not self.pods(name), f"Legacy writer {name} still has a Pod")
        for pod in live_pods(self.kube("get", "pods")["items"]):
            require(
                not any(
                    v.get("persistentVolumeClaim", {}).get("claimName") in portable.CLAIMS
                    for v in pod["spec"].get("volumes", [])
                ),
                f"Pod {pod['metadata']['name']} still mounts a legacy claim",
            )
        record = self.state.get("backup")
        if record:
            checks.verify_backup(self, record, stopped=True)
        else:
            require(
                not self.get("deployment", ar.BACKUP_MONITOR),
                "A backup monitor appeared that the freeze did not record",
            )

    def web_is_legacy(self):
        dep = self.kube("get", "deployment", "gemini-studio")
        return any(
            "persistentVolumeClaim" in v
            for v in dep["spec"]["template"]["spec"]["volumes"]
        )

    def bindings(self):
        result = {}
        for name in sorted(portable.CLAIMS):
            claim = self.kube("get", "pvc", name)
            volume = self.kube("get", "pv", claim["spec"]["volumeName"])
            require(
                claim["status"]["phase"] == "Bound"
                and volume["spec"]["persistentVolumeReclaimPolicy"] == "Retain"
                and volume["spec"]["claimRef"]["uid"] == claim["metadata"]["uid"],
                f"Rollback claim {name} is unsafe",
            )
            result[name] = [
                claim["metadata"]["uid"], claim["spec"]["volumeName"],
                volume["metadata"]["uid"],
            ]
        return result

    def claims_unchanged(self):
        require(self.bindings() == self.state["bindings"], "Legacy claims changed")

    def dispatcher_settings(self):
        obj = self.get("configmap", "gemini-dispatcher-settings", ns=CONTROL)
        return json.loads(obj["data"]["dispatcher.json"]) if obj else None

    def set_dispatcher_suspended(self, value):
        cron = self.get("cronjob", DISPATCHER, ns=CONTROL)
        if cron and bool(cron["spec"].get("suspend")) is not value:
            self.patch("cronjob", cron, [
                {"op": "add", "path": "/spec/suspend", "value": value}
            ], ns=CONTROL)

    def dispatcher_idle(self):
        cron = self.get("cronjob", DISPATCHER, ns=CONTROL)
        settings = self.dispatcher_settings()
        return (
            not cron
            or cron["spec"].get("suspend") is True
            or not settings
            or settings.get("enabled") is not True
            or not any(settings.get("maxOutstanding", {}).values())
        )

    def jobs(self):
        return [
            job for job in self.kube("get", "jobs", "-l", PRODUCER)["items"]
            if not any(
                c["type"] in ("Complete", "Failed") and c["status"] == "True"
                for c in job.get("status", {}).get("conditions", [])
            )
        ]

    # Database.

    def probe_database(self):
        return self.database(self.state["images"]["web"])

    def export_required(self, report):
        """True once portable holds anything the legacy claims cannot reproduce.

        Before ingress reopens no user can write. Results of the queued
        background Jobs derive from the frozen files, so legacy can redo them.
        """
        if self.state.get("reopened"):
            return True
        if not checks.writes_since_baseline(report):
            return False
        return not (
            self.state.get("background_admitted")
            and not report["generationRequests"]
            and report["projections"] == self.state["baseline"]["liveImages"]
        )

    # Forward operations.

    def freeze(self, *, artifacts, values_path=None):
        switch = self.authorize()
        state = self.load()
        sha = self.env["GITHUB_SHA"]
        if state and state["stage"] == "rolled-back" and "token" not in state:
            state = None
        if state and state["id"] == switch["id"]:
            require(state["stage"] in FORWARD, "This cutover id was rolled back or is rolling back")
            if state["stage"] == "frozen":
                return self.handoff_publication()
            if rank(state["stage"]) > rank("frozen"):
                raise Handoff("The freeze already finished; dispatch operation=activate.")
        else:
            require(
                not state or state["stage"] in ("rolled-back", "complete"),
                "Another cutover is unfinished; finish or roll it back first",
            )
            require(
                not state or state["stage"] != "complete",
                "Gemini is already portable",
            )
            state = None
        values_path = values_path or ar.gemini_values()
        values = yaml.safe_load(values_path.read_text())
        require(values.get("portable") is True, "Commit the reviewed portable values first")
        if not state:
            existing = self.get("configmap", STATE, ns=CONTROL)
            self.state = {
                "id": switch["id"], "stage": "holding",
                "history": [["holding", int(self.clock())]],
                "sequence": json.loads(existing["data"]["state"])["sequence"] if existing else 0,
                "images": values["portableRelease"]["images"],
                "source_revision": values["portableRelease"]["sourceRevision"],
            }
            self.save()
        require(
            self.state["images"] == values["portableRelease"]["images"],
            "Portable pins changed since the cutover started",
        )
        # Wake the target and confirm readiness before anything is fenced.
        self.hold()
        if self.state["stage"] == "holding":
            self.wait(self.legacy_ready, "Legacy Studio did not become ready; nothing was fenced")
            failures = checks.failures(checks.preflight(
                self, values_path=values_path, artifacts=artifacts,
            ))
            require(not failures, "Preflight failed, nothing was fenced: " + "; ".join(failures))
            app = self.kube(
                "get", "applications.argoproj.io", "homelab-gemini-studio", ns="argocd"
            )
            previous = app["spec"]["source"]["targetRevision"]
            full_backup, backup = checks.observe_backup(self)
            # Backup turned off earlier leaves its four objects awaiting a prune.
            drift = ar.BACKUP_RESOURCES if backup and not full_backup else ()
            require(
                app["spec"] == ar.application("gemini", previous)["spec"]
                and ar.healthy_studio(app, previous, permitted_drift=drift, pruning=True),
                "Legacy Gemini Studio must be healthy at its recorded revision",
            )
            self.state.update(
                legacy_app={"uid": app["metadata"]["uid"], "spec": app["spec"]},
                legacy_revision=previous,
            )
            report = self.probe_database()
            require(
                checks.destination_virgin(report),
                "The destination already holds a catalog; a publication made before "
                "the freeze is not the final frozen publication",
            )
            replicas = {
                name: self.kube("get", "deployment", name)["spec"]["replicas"]
                for name in LEGACY_WRITERS
            }
            templates = {
                name: checks.template_intent(self.kube("get", "deployment", name))
                for name in LEGACY_WRITERS
            }
            self.save(
                "fencing", virgin_at_freeze=True, replicas=replicas, legacy_templates=templates,
                full_backup=full_backup, backup=backup,
                bindings=self.bindings(), fenced_at=self.clock(),
                token=f"{TOKEN}{self.state['id']}:{uuid.uuid4()}",
            )
        if self.state["stage"] == "fencing":
            self.set_drain(self.state["token"])
            capture = self.state["full_backup"]
            if self.kube("get", "service", GATEWAY)["spec"]["selector"] == OPEN:
                self.wait_drained(OPEN, capture=capture)
            self.close_route()
            self.wait_drained(CLOSED, capture=capture)
            self.save("drained")
        self.ingress_closed()
        for name in LEGACY_WRITERS:
            self.stop(name)
        if self.state["backup"]:
            checks.verify_backup(self, self.state["backup"], stopped=False)
            self.stop(ar.BACKUP_MONITOR)
        self.legacy_stopped()
        self.claims_unchanged()
        fence = digest({
            "id": self.state["id"], "bindings": self.state["bindings"],
            "token": self.state["token"], "revision": self.state["legacy_revision"],
        })
        self.save("frozen", writer_fence_digest=fence, release_revision=sha)
        self.handoff_publication()

    def legacy_ready(self):
        for name in LEGACY_WRITERS:
            dep = self.kube("get", "deployment", name)
            if dep.get("status", {}).get("readyReplicas", 0) != dep["spec"]["replicas"]:
                return False
        return self.kube("get", "deployment", "gemini-studio")["spec"]["replicas"] == 1

    def handoff_publication(self):
        raise Handoff(
            "Legacy writers are frozen. Publish the final catalog with writerFenceDigest "
            f"{self.state['writer_fence_digest']}, then have the database operator set "
            "gemini.mega_ownership.handoff_initialized = true, store the publication record "
            "secret and dispatch operation=activate."
        )

    def verify_publication(self, record):
        require(record, "Supply the publication record of the final frozen catalog")
        checks.validate_publication_record(record)
        require(
            record["writerFenceDigest"] == self.state["writer_fence_digest"],
            "The publication was approved for a different writer fence",
        )
        require(self.state.get("virgin_at_freeze") is True, "The freeze did not observe an empty destination")
        report = self.probe_database()
        checks.verify_receipt(report, record)
        self.save(
            "publication-verified",
            publication={k: record[k] for k in ("catalogChanges", "chats", "images", "jobs")},
            publication_digest=digest(record),
            baseline={"generation": record["catalogChanges"], "jobs": record["jobs"],
                      "liveImages": report["projections"]},
        )

    def activate(self, *, publication=None, token=""):
        switch = self.authorize()
        state = self.resume(switch)
        stage = state["stage"]
        if stage == "complete":
            self.verify_complete()
            return
        require(
            stage in FORWARD or stage == "quiesced",
            "Rollback is in progress; dispatch operation=rollback",
        )
        require(
            stage == "quiesced" or rank(stage) >= rank("frozen"),
            "The freeze is incomplete; dispatch operation=freeze",
        )
        require(
            state["release_revision"] == self.env["GITHUB_SHA"]
            or self.unchanged_release(state["release_revision"]),
            "Studio chart, values or pins changed since the freeze; roll back first",
        )
        self.hold()
        if stage == "quiesced":
            require(token, "Missing release-ci token")
            self.save("synced")
        if rank(self.state["stage"]) < rank("reopening"):
            # A management apply merges the open selector back; close it again.
            self.close_route()
            self.legacy_stopped()
            self.claims_unchanged()
        if self.state["stage"] == "frozen":
            self.verify_publication(publication)
        if rank(self.state["stage"]) < rank("synced"):
            self.sync_portable(token)
        if rank(self.state["stage"]) < rank("web-ready"):
            self.start_web()
        elif self.state["stage"] != "reopening" and not self.web_ready():
            self.wait(self.demand_web, "Portable Studio did not return", timeout=1500, interval=10)
        if self.state["stage"] == "web-ready":
            self.verify_web()
        if self.state["stage"] == "verified":
            self.admit_background()
        if self.state["stage"] in ("background-ready", "reopening"):
            self.reopen()

    def update(self, *, artifacts, token=""):
        """Move portable Studio to the merged release, through the same checks.

        Also the way out of a release that does not start: merge a fix or a
        revert and dispatch this again.
        """
        switch = self.authorize()
        state = self.resume(switch)
        stage = state["stage"]
        require(
            state.get("reopened") and (stage in FORWARD or stage in ("quiescing", "quiesced")),
            "Only a finished cutover can be updated",
        )
        require(token, "Missing release-ci token")
        sha = self.env["GITHUB_SHA"]
        if self.unchanged_release(state["release_revision"]):
            if stage == "complete":
                # Also releases a hold left by an interruption in the last step.
                return self.verify_complete()
            raise Handoff("This release was already started; dispatch operation=activate.")
        # Everything that can be refused is refused while Studio still serves.
        values = yaml.safe_load(ar.gemini_values().read_text())
        checks.verify_release(self, values, artifacts, sha)
        self.quiesce()
        self.save(
            "syncing", release_revision=sha,
            images=values["portableRelease"]["images"],
            source_revision=values["portableRelease"]["sourceRevision"],
        )
        self.activate(token=token)

    def unchanged_release(self, revision):
        paths = (
            "charts/homelab-gemini-studio", "apps/platform/gemini-studio",
            "config/environments/kubernetes/homelab/gemini-values.yaml",
            "kubernetes/platform/main/argocd/applications/gemini-portable.yaml",
        )
        return not self.run(
            "git", "-C", str(ar.ROOT), "diff", "--name-only", revision, "HEAD", "--", *paths
        ).strip()

    def desired_portable(self):
        return ar.render_source(
            ar.application("gemini", self.state["release_revision"], portable_studio=True)
            ["spec"]["source"],
            ar.gemini_values(),
        )

    def sync_portable(self, token):
        require(token, "Missing release-ci token")
        user = self.api(token)
        require(
            user.get("loggedIn") and user.get("username") == "release-ci",
            "Expected release-ci identity",
        )
        if self.state["stage"] == "publication-verified":
            self.save("syncing")
        docs = self.desired_portable()
        self.run("kubectl", "-n", NS, "apply", "-f", str(ar.ARGO / "destination-gemini-portable.yaml"))
        # Argo may only patch, so the reviewed additions are created stopped.
        for key in sorted(portable.PORTABLE_ONLY):
            kind, name = key
            if not self.get(kind, name):
                obj = docs[key]
                if kind == "Deployment":
                    require(obj["spec"]["replicas"] == 0, "Portable bootstrap may not start a writer")
                self.kube("create", "-f", "-", obj=obj)
        web = self.kube("get", "deployment", "gemini-studio")
        require(web["spec"]["replicas"] == 0 and not self.pods("gemini-studio"), "Studio web must be stopped")
        selector = web["spec"]["template"]["spec"]["nodeSelector"]
        if HOSTNAME in selector and self.web_is_legacy():
            # Argo ignores this coordinator field, so the legacy pin must be removed here.
            self.patch("deployment", web, [{
                "op": "remove",
                "path": "/spec/template/spec/nodeSelector/kubernetes.io~1hostname",
            }])
        self.park(portable.LEGACY_ONLY, True)
        if self.state["backup"]:
            self.park(ar.BACKUP_RESOURCES, True)
        self.park(portable.PORTABLE_ONLY, False)
        desired = ar.application("gemini", self.state["release_revision"], portable_studio=True)
        self.sync(token, desired)
        self.verify_portable_intent(docs)
        self.save("synced", synced=True)

    def park(self, keys, parked):
        for kind, name in sorted(keys):
            obj = self.get(kind, name)
            if not obj or ar.TRACKING not in obj["metadata"].get("annotations", {}):
                require(obj or kind != "PersistentVolumeClaim", f"Rollback claim {name} is missing")
                continue
            service = self.kube("get", "service", GATEWAY)
            endpoints = legacy.serving_endpoints(self.kube, GATEWAY)
            operations = portable.parking_patch(
                obj, parked=parked, gateway=service, endpoints=endpoints,
            )
            if operations:
                self.kube("patch", kind, name, "--type=json", "-p", json.dumps(operations))

    def sync(self, token, desired):
        name = desired["metadata"]["name"]
        sha = desired["spec"]["source"]["targetRevision"]
        current = self.kube("get", "applications.argoproj.io", name, ns="argocd")
        require(
            current["metadata"]["uid"] == self.state["legacy_app"]["uid"]
            and not current.get("operation")
            and not current["metadata"].get("finalizers"),
            "The Studio Application is not safe to synchronize",
        )
        self.kube("apply", "-f", "-", ns="argocd", obj=desired)
        live = self.api(token, name)
        require(live["spec"] == desired["spec"] and not live.get("operation"), "Refusing unsafe synchronization")
        self.api(token, name, {
            "revision": sha, "prune": False, "dryRun": False,
            "syncOptions": {"items": desired["spec"]["syncPolicy"]["syncOptions"]},
        })

        def converged():
            app = self.kube("get", "applications.argoproj.io", name, ns="argocd")
            phase = app.get("status", {}).get("operationState", {}).get("phase")
            require(
                app.get("operation") or phase not in ("Failed", "Error"),
                "Argo CD sync failed",
            )
            return ar.healthy(app, sha)

        self.wait(converged, "Timed out waiting for the pinned revision", timeout=900)

    def verify_portable_intent(self, docs):
        for (kind, name), want in docs.items():
            if kind != "Deployment":
                continue
            live = self.kube("get", "deployment", name)
            checks.require_portable(live, want)
        self.claims_unchanged()
        if self.state["backup"]:
            checks.verify_backup(self, self.state["backup"], stopped=True)

    def start_web(self):
        record_stage = self.state["stage"]
        docs = self.desired_portable()
        self.verify_portable_intent(docs)
        if self.gateway_policy() != portable_policy():
            raise Handoff(
                "Portable manifests are synced and stopped. Merge portableGateway: true, "
                "dispatch the management apply from main, then dispatch operation=activate "
                "again."
            )
        self.ingress_closed()
        checks.require_coordinator(self)
        if record_stage == "synced":
            self.ingress_closed()
            self.legacy_stopped()
            require(
                self.dispatcher_idle() and not self.jobs(),
                "Keep the dispatcher caps at zero until the web checks pass",
            )
            report = self.probe_database()
            require(
                self.state.get("reopened") or not self.export_required(report),
                "The destination changed after the publication was verified",
            )
            if report["megaHandoff"] is not True:
                raise Handoff(
                    "The MEGA handoff is not confirmed. With legacy sync stopped, the database "
                    "operator sets gemini.mega_ownership.handoff_initialized = true, then "
                    "dispatch operation=activate again."
                )
            checks.dry_run_startup(self)
            # Recorded before the gate opens: from here portable may have written.
            self.save("web-starting", web_started=True)
        self.ingress_closed()
        self.legacy_stopped()
        self.set_drain("")
        try:
            self.wait(self.demand_web, "Portable Studio did not become ready", timeout=1500, interval=10)
        except ValueError:
            self.set_drain(self.state["token"])
            raise
        self.save("web-ready")

    def demand_web(self):
        self.ingress_closed()
        if self.web_ready():
            return True
        # One tracked request through the closed gateway creates coordinator demand.
        self.gateway_exec(checks.DEMAND)
        return False

    def web_ready(self):
        hosts = set()
        for name in PORTABLE_WEB:
            dep = self.kube("get", "deployment", name)
            status = dep.get("status", {})
            if (
                dep["spec"]["replicas"] != 1
                or status.get("readyReplicas") != 1
                or status.get("observedGeneration", 0) < dep["metadata"].get("generation", 0)
            ):
                return False
            pods = self.pods(name)
            if len(pods) != 1 or not legacy.active_ready(pods[0]):
                return False
            hosts.add(pods[0]["spec"]["nodeName"])
        require(len(hosts) == 1, "Portable roles are split across workers")
        return True

    def verify_web(self):
        self.ingress_closed()
        self.legacy_stopped()
        require(self.web_ready(), "Portable Studio is not ready")
        pod = self.pods("gemini-studio")[0]["metadata"]["name"]
        for path in ("/live", "/ready"):
            self.wait(
                lambda path=path: self.web_probe(pod, path),
                f"Portable Studio {path} did not acknowledge", timeout=60, interval=2,
            )
        observed = self.gateway_exec(checks.OWNER_ACCESS)
        require(
            observed["denied"] == [403, 403, 403],
            "The gateway accepted a request that is not the owner's",
        )
        require(observed["owner"] == [200, 200, 200], "Owner access failed")
        require(observed["image"] in (200, None), "Studio could not read a published object")
        baseline = self.state["baseline"]
        if not self.state.get("reopened"):
            require(
                observed["chats"] == self.state["publication"]["chats"]
                and observed["images"] == baseline["liveImages"]
                and (observed["image"] == 200 or not baseline["liveImages"]),
                "Studio serves different records from the verified publication",
            )
            report = self.probe_database()
            require(
                report["owner"] and not self.export_required(report),
                "Integrity check failed after the web start",
            )
        self.save("verified", checks={k: observed[k] for k in ("chats", "images")})

    def admit_background(self):
        self.ingress_closed()
        self.legacy_stopped()
        config = self.get("configmap", "gemini-background-jobs")
        require(config, "Portable Job templates are missing")
        if self.state.get("suspended_dispatcher"):
            self.set_dispatcher_suspended(False)
            self.save(suspended_dispatcher=False)
        settings = self.dispatcher_settings()
        cron = self.get("cronjob", DISPATCHER, ns=CONTROL)
        if not (
            cron and not cron["spec"].get("suspend") and settings
            and settings.get("enabled") is True
            and settings.get("templateUID") == config["metadata"]["uid"]
            and settings.get("studioRevision") == self.state["source_revision"]
            and settings.get("templateSha256") == checks.template_hashes(config)
            and all(settings.get("maxOutstanding", {}).get(r, 0) > 0 for r in ("compression", "sync"))
        ):
            self.save(background_admitted=True)
            raise Handoff(
                "Web checks passed with ingress closed. Admit background work through the "
                "management apply with templateUID " + config["metadata"]["uid"]
                + ", studioRevision " + self.state["source_revision"]
                + ", templateSha256 " + json.dumps(checks.template_hashes(config))
                + " and non-zero role caps, then dispatch operation=activate again."
            )
        checks.dry_run_jobs(self, config)
        self.save(background_admitted=True)
        failed = [
            job for job in self.kube("get", "jobs", "-l", PRODUCER)["items"]
            if any(c["type"] == "Failed" and c["status"] == "True"
                   for c in job.get("status", {}).get("conditions", []))
        ]
        require(not failed, "A background Job failed; inspect it before reopening")
        self.save("background-ready")

    def reopen(self):
        self.legacy_stopped()
        self.claims_unchanged()
        require(self.web_ready(), "Portable Studio is not ready")
        if self.state["stage"] == "background-ready":
            self.ingress_closed()
            self.set_drain("")
            # Recorded first: an interrupted reopen may already have served users.
            self.save("reopening", reopened=True)
        self.open_route()
        self.save("complete")
        self.release_hold()

    def verify_complete(self):
        require(
            self.kube("get", "service", GATEWAY)["spec"]["selector"] == OPEN
            and self.gateway_policy() == portable_policy(),
            "The cutover completed earlier, but the gateway is not serving portable Studio",
        )
        self.release_hold()

    # Rollback.

    def quiesce(self):
        """Close ingress and stop every portable writer, without touching legacy."""
        switch = self.authorize()
        state = self.resume(switch)
        require(state.get("web_started"), "Portable Studio never started; use rollback")
        require(state["stage"] not in ("restoring", "reopening-legacy", "rolled-back"), "Already rolling back")
        self.hold()
        if state["stage"] != "quiesced":
            self.save("quiescing")
        self.close_route()
        cron = self.get("cronjob", DISPATCHER, ns=CONTROL)
        if cron and not cron["spec"].get("suspend"):
            self.save(suspended_dispatcher=True)
            self.set_dispatcher_suspended(True)
        for job in self.jobs():
            if job["spec"].get("suspend"):
                self.run("kubectl", "-n", NS, "delete", "job", job["metadata"]["name"],
                         "--cascade=foreground", "--wait=true", "--timeout=60s")
        # Running Jobs call the web process, which refuses work once it drains.
        self.wait(lambda: not self.jobs(), "Background Jobs did not finish", timeout=900)
        web = self.pods("gemini-studio")
        # Before reopening nothing can send work, so a broken role must not
        # block the way back. Afterwards the zero-work acknowledgement is required.
        drain = bool(self.state.get("reopened") and web and legacy.active_ready(web[0]))
        self.set_drain(self.state["token"])
        if drain:
            # Each quiesce needs its own acknowledgement.
            self.save(fenced_at=self.clock())
            self.wait_drained(CLOSED)
        for name in reversed(PORTABLE_WEB):
            self.stop(name)
        for role in ("gemini-compression", "gemini-sync"):
            require(not self.pods(role), f"{role} still has a Pod")
        self.save("quiesced", drain_observed=drain)

    def rollback(self, *, export=None, token=""):
        switch = self.authorize()
        state = self.resume(switch)
        stage = state["stage"]
        if stage == "rolled-back":
            require(self.kube("get", "service", GATEWAY)["spec"]["selector"] == OPEN, "Legacy ingress is closed")
            self.release_hold()
            return
        if rank(stage) < rank("frozen") and stage in FORWARD:
            return self.restore_legacy(token)
        if state.get("web_started") and stage not in ("restoring", "reopening-legacy"):
            if self.export_required(self.probe_database()):
                require(
                    export,
                    "Portable Studio holds writes the legacy claims do not. Dispatch "
                    "operation=quiesce, export the later writes, review the export manifest "
                    "and rerun rollback with it. Nothing was changed.",
                )
                require(stage == "quiesced", "Dispatch operation=quiesce before supplying an export")
            if stage != "quiesced":
                self.quiesce()
            report = self.probe_database()
            if self.export_required(report):
                require(export, "Writes arrived while stopping portable Studio; an export is now required")
                checks.verify_export(export, self.state, report, self.clock())
                self.save(export_digest=digest(export))
        self.restore_legacy(token)

    def restore_legacy(self, token):
        self.hold()
        state = self.state
        if "token" not in state:
            # Interrupted before the fence was attempted.
            require(
                self.kube("get", "service", GATEWAY)["spec"]["selector"] == OPEN,
                "Unexpected fence without a recorded cutover token",
            )
            self.save("rolled-back")
            self.release_hold()
            return
        if state["stage"] != "reopening-legacy":
            self.save("restoring")
            self.set_drain(self.state["token"])
            self.close_route()
            for name in ("gemini-sync-owner", "gemini-generation"):
                self.stop(name)
            if not self.web_is_legacy():
                self.stop("gemini-studio")
            require(not self.jobs(), "Portable background Jobs are still running")
            self.claims_unchanged()
            self.require_handoff_reset()
            self.release_portable_placement()
            if self.state.get("backup"):
                checks.verify_backup(self, self.state["backup"], stopped=False)
            # Once the writers are back, nothing is parked or synchronized again.
            if not self.state.get("legacy_restored") and not self.legacy_synced():
                require(token, "Missing release-ci token")
                self.park(portable.PORTABLE_ONLY, True)
                self.park(portable.LEGACY_ONLY, False)
                if self.state.get("backup"):
                    # Legacy renders them again only while full backup is on.
                    self.park(ar.BACKUP_RESOURCES, not self.state["full_backup"])
                self.sync(token, self.legacy_application(hold_monitor=self.monitor_held()))
            for name in LEGACY_WRITERS:
                checks.require_intent(
                    self.kube("get", "deployment", name), self.state["legacy_templates"][name]
                )
            for name in reversed(LEGACY_WRITERS):
                self.scale(name, self.state["replicas"][name])
            self.wait(self.legacy_ready, "Legacy Studio did not become ready", timeout=900)
            self.claims_unchanged()
            if not self.state.get("legacy_restored"):
                self.save(legacy_restored=True)
            # Studio web is back before anything that reads its backups.
            self.restore_monitor()
        if self.gateway_policy() != "gemini-studio":
            raise Handoff(
                "Legacy Studio is ready behind closed ingress. Merge portableGateway: false "
                "(leave the portable values until the rollback finishes), dispatch the "
                "management apply to restore the gemini-studio policy, then rerun "
                "operation=rollback."
            )
        self.require_no_portable_writer()
        if self.state["stage"] != "reopening-legacy":
            self.set_drain(self.state["token"])
            self.close_route()
            self.save(fenced_at=self.clock())
            # The restored legacy Studio may capture before it acknowledges.
            self.wait_drained(CLOSED, capture=self.state.get("full_backup", False))
            self.set_drain("")
            self.save("reopening-legacy")
        require(self.legacy_ready(), "Legacy Studio is not ready")
        self.open_route()
        self.save("rolled-back")
        self.release_hold()

    def legacy_application(self, *, hold_monitor=False):
        """The recorded legacy Application, optionally leaving monitor replicas alone."""
        revision = self.state["legacy_revision"]
        require(
            ar.application("gemini", revision)["spec"] == self.state["legacy_app"]["spec"],
            "Legacy Application policy changed",
        )
        return ar.application("gemini", revision, hold_backup_monitor=hold_monitor)

    def monitor_held(self):
        """True while a sync must not start the monitor ahead of Studio web."""
        return bool(
            self.state.get("full_backup")
            and self.kube("get", "deployment", ar.BACKUP_MONITOR)["spec"]["replicas"] == 0
        )

    def legacy_healthy(self):
        """Backup turned off before the cutover leaves its four objects awaiting a prune."""
        app = self.kube("get", "applications.argoproj.io", "homelab-gemini-studio", ns="argocd")
        retained = self.state.get("backup") and not self.state["full_backup"]
        return ar.healthy_studio(
            app, self.state["legacy_revision"], pruning=True,
            permitted_drift=ar.BACKUP_RESOURCES if retained else (),
        )

    def legacy_synced(self):
        """Judge by the live objects: an interrupted rollback may have only applied."""
        app = self.kube("get", "applications.argoproj.io", "homelab-gemini-studio", ns="argocd")
        # A stopped monitor requires the holding policy, however stale Argo's status is.
        return (
            app["spec"] == self.legacy_application(hold_monitor=self.monitor_held())["spec"]
            and self.legacy_healthy()
            and all(
                checks.template_intent(self.kube("get", "deployment", name))
                == self.state["legacy_templates"][name]
                for name in LEGACY_WRITERS
            )
        )

    def monitor_ready(self):
        dep = self.kube("get", "deployment", ar.BACKUP_MONITOR)
        pods = self.pods(ar.BACKUP_MONITOR)
        return (
            dep.get("status", {}).get("readyReplicas") == dep["spec"]["replicas"] == len(pods)
            and all(legacy.active_ready(pod) for pod in pods)
        )

    def restore_monitor(self):
        """Start the recorded monitor, then return the Application to its recorded spec."""
        record = self.state.get("backup")
        if not record:
            return
        checks.verify_backup(self, record, stopped=False)
        if record["replicas"]:
            self.scale(ar.BACKUP_MONITOR, record["replicas"])
            self.wait(self.monitor_ready, "The backup monitor did not become ready", timeout=900)
        desired = self.legacy_application()
        app = self.kube("get", "applications.argoproj.io", desired["metadata"]["name"], ns="argocd")
        if app["spec"] != desired["spec"]:
            require(
                app["spec"] == self.legacy_application(hold_monitor=True)["spec"]
                and not app.get("operation"),
                "Unexpected live Application policy",
            )
            self.kube("apply", "-f", "-", ns="argocd", obj=desired)
        self.wait(self.legacy_healthy, "Legacy Studio did not return to Synced", timeout=900)

    def require_handoff_reset(self):
        """The durable MEGA claim must be released and reset before legacy sync runs."""
        if "writer_fence_digest" not in self.state:
            return
        report = self.probe_database()
        if report["megaHandoff"] or report["megaOwned"]:
            raise Handoff(
                "Portable writers are stopped. The database operator confirms the sync owner "
                "is gone, sets gemini.mega_ownership.handoff_initialized = false with no "
                "owner_token, then rerun operation=rollback."
            )

    def require_no_portable_writer(self):
        for name in ("gemini-generation", "gemini-sync-owner"):
            require(not self.pods(name), f"Portable writer {name} still has a Pod")
        require(self.web_is_legacy(), "Studio web is still portable")

    def release_portable_placement(self):
        """Keep the retained portable Deployments, without their ownership selector.

        The coordinator treats any owner selector as an active portable release
        and refuses every pass while legacy compression has replicas.
        """
        for name in ("gemini-studio", "gemini-generation", "gemini-sync-owner"):
            dep = self.get("deployment", name)
            if not dep or (name == "gemini-studio" and self.web_is_legacy()):
                continue
            template = dep["spec"]["template"]
            require(dep["spec"]["replicas"] == 0, f"{name} must be stopped")
            operations = [
                {"op": "remove", "path": "/spec/template/metadata/annotations/" + key.replace("/", "~1")}
                for key in RUNTIME_ANNOTATIONS
                if key in (template["metadata"].get("annotations") or {})
            ]
            selector = template["spec"].get("nodeSelector", {})
            if name != "gemini-studio" and OWNER in selector:
                operations.append({
                    "op": "remove",
                    "path": "/spec/template/spec/nodeSelector/" + OWNER.replace("/", "~1"),
                })
            if operations:
                self.patch("deployment", dep, operations)

    def status(self):
        state = self.load()
        if not state:
            return {"stage": "none", "next": "preflight, then freeze"}
        stage = state["stage"]
        if stage == "complete":
            following = (
                "none; rollback requires quiesce and a reviewed export"
                if self.unchanged_release(state["release_revision"])
                else "operation=update; the merged Studio release is not deployed"
            )
        elif stage == "rolled-back":
            following = "none; a new attempt needs a new id and an empty destination"
        elif stage in BACKWARD:
            following = "operation=rollback" + (" or operation=activate" if stage == "quiesced" else "")
        elif rank(stage) < rank("frozen"):
            following = "operation=freeze, or operation=rollback"
        else:
            following = "operation=activate, or operation=rollback"
        return {
            "id": state["id"], "stage": stage, "next": following,
            "web_started": bool(state.get("web_started")),
            "reopened": bool(state.get("reopened")),
            "writer_fence_digest": state.get("writer_fence_digest"),
            "history": [
                [name, datetime.fromtimestamp(at).isoformat()] for name, at in state["history"]
            ],
        }


def portable_policy():
    return "gemini-studio-portable"


def secret_json(name):
    value = os.environ.pop(name, "")
    return json.loads(value) if value.strip() else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=[
        "preflight", "stage", "freeze", "activate", "update", "quiesce", "rollback", "status",
    ])
    parser.add_argument("--values", type=Path, help="Candidate portable values for preflight")
    parser.add_argument("--artifacts", type=Path, help="Private studio-release.json")
    parser.add_argument(
        "--database-probe", action="store_true",
        help="Let preflight create one short-lived read-only database Pod",
    )
    args = parser.parse_args()
    os.umask(0o077)
    receipt = secret_json("GEMINI_STUDIO_RELEASE_RECEIPT")
    publication = secret_json("GEMINI_CUTOVER_PUBLICATION")
    export = secret_json("GEMINI_CUTOVER_ROLLBACK_EXPORT")
    token = os.environ.pop("ARGOCD_AUTH_TOKEN", "")
    if args.artifacts:
        receipt = json.loads(args.artifacts.read_text())
    cutover = Cutover()
    try:
        if args.operation == "preflight":
            values = (args.values or ar.gemini_values()).resolve()
            results = checks.preflight(
                cutover, values_path=values, artifacts=receipt, token=token,
                database_probe=args.database_probe,
            )
            for name, problem in results:
                print(("PASS " if problem is None else "FAIL ") + name + ("" if problem is None else ": " + problem))
            if checks.failures(results):
                raise SystemExit(1)
        elif args.operation == "stage":
            cutover.authorize()
            checks.stage(cutover)
            print("Staged the inert portable Argo Role and Job templates")
        elif args.operation == "freeze":
            cutover.freeze(artifacts=receipt)
        elif args.operation == "status":
            print(json.dumps(cutover.status(), indent=2))
        else:
            if args.operation == "activate":
                cutover.activate(publication=publication, token=token)
            elif args.operation == "update":
                cutover.update(artifacts=receipt, token=token)
            elif args.operation == "quiesce":
                cutover.quiesce()
            else:
                cutover.rollback(export=export, token=token)
            print(f"Gemini cutover {args.operation} finished at stage {cutover.state['stage']}")
    except Handoff as waiting:
        print("WAITING, not complete. " + str(waiting))
        raise SystemExit(3) from None
    except Exception as error:
        message = str(error) if isinstance(error, ValueError) else "private diagnostics suppressed"
        try:
            following = json.dumps(cutover.status())
        except Exception:
            following = "status unavailable; run operation=status before anything else"
        print(f"STOPPED, not complete. {message}. Holds and fences are retained. {following}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
