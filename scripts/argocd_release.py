"""Guarded Helm adoption and explicit SHA-pinned Argo CD releases."""

import argparse
import copy
import base64
import hashlib
import http.client
import json
import os
import re
import select
import socket
import ssl
import subprocess
import sys
import time
from pathlib import Path

import yaml

import chat_cutover as cutover
import gemini_legacy_release as legacy_studio
import gemini_portable_release as studio
from main_cluster_guard import SERVICE_HOST, service_node
from gemini_legacy_release import release_phase

ROOT = Path(__file__).resolve().parents[1]
ARGO = ROOT / "kubernetes/platform/main/argocd"
TF = ROOT / "live/kubernetes/homelab"
NS = "homelab-services"
REPO = "TusharSariya/aws-account-infra"
UNITS = {"gemini": "helm_release.gemini[0]", "llm-chat": "helm_release.llm_chat"}
BACKUP_MONITOR = studio.BACKUP_MONITOR
BACKUP_RESOURCES = studio.BACKUP_RESOURCES
BACKUP_MARKER = "homelab.tfdraw.dev/full-backup-bootstrap"

TRACKING = "argocd.argoproj.io/tracking-id"
PROBE_ATTEMPTS = 5


def require(condition, message):
    if not condition:
        raise ValueError(message)


def transferred(root=TF):
    units = []
    for unit in UNITS:
        name = unit + ".tf"
        if (root / name).read_bytes() == (
            root / "transfers" / (name + ".tmpl")
        ).read_bytes():
            units.append(unit)
    require(units != ["llm-chat"], "Gemini must transfer first")
    return units


def application(unit, sha, *, grouped=False, portable_studio=False, hold_backup_monitor=False):
    require(
        not portable_studio or unit == "gemini",
        "Portable Studio is a Gemini release mode",
    )
    require(re.fullmatch("[0-9a-f]{40}", sha), "Expected a full Git SHA")
    template = "gemini-portable" if portable_studio else unit
    obj = yaml.safe_load((ARGO / "applications" / (template + ".yaml")).read_text())
    obj["spec"]["source"]["targetRevision"] = sha
    if grouped:
        require(unit == "llm-chat", "Only Chat has a runtime-managed hostname")
        for entry in obj["spec"]["ignoreDifferences"]:
            if entry["name"] == "open-webui":
                entry["jsonPointers"].append(
                    "/spec/template/spec/nodeSelector/kubernetes.io~1hostname"
                )
    if hold_backup_monitor:
        require(
            unit == "gemini" and not portable_studio,
            "Only a legacy Studio rollback may hold its backup monitor",
        )
        obj["spec"]["ignoreDifferences"].append(
            {
                "group": "apps",
                "kind": "Deployment",
                "namespace": NS,
                "name": BACKUP_MONITOR,
                "jsonPointers": ["/spec/replicas"],
            }
        )
    require(
        obj["metadata"].get("namespace") == "argocd"
        and not obj["metadata"].get("finalizers")
        and not obj.get("operation")
        and obj["spec"]["project"] == "homelab-apps"
        and obj["spec"]["syncPolicy"]
        == {
            "syncOptions": [
                "RespectIgnoreDifferences=true",
                "FailOnSharedResource=true",
                "Prune=false",
                "Delete=false",
            ]
        },
        "Unsafe Application settings",
    )
    if portable_studio:
        studio.verify_policy(application(unit, sha), obj)
    return obj


def child_environment():
    sensitive = {
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "TS_OPERATOR_CLIENT_ID",
        "TS_OPERATOR_CLIENT_SECRET",
        "GHCR_READ_USER",
        "GHCR_READ_TOKEN",
        "POSTGRES_BACKUP_CREDENTIALS_B64",
        "LLM_CHAT_SECRETS_B64",
        "TALOS_SECRETS_B64",
        "ARGOCD_AUTH_TOKEN",
        "HOMELAB_RELEASE_TOKEN",
        "ARGOCD_BACKUP_RECEIPT",
    }
    return {k: v for k, v in os.environ.items() if k not in sensitive}


def run(*args, data=None, env=None):
    if env is None:
        env = child_environment()
    result = subprocess.run(
        args, check=False, input=data, capture_output=True, timeout=90, env=env
    )
    if result.returncode and args[:7] == (
        "kubectl", "-n", NS, "--request-timeout=30s", "patch", "lease", legacy_studio.GATEWAY,
    ):
        # Recognize a definite server-side rejection. kubectl hides which JSON
        # Patch test failed behind a generic 422, so the caller must re-read the
        # Lease and retry only when nothing but its heartbeat moved. A transport
        # failure leaves the hold for investigation.
        error = result.stderr.decode(errors="replace").strip()
        if error == (
            "The request is invalid: the server rejected our request due to an error in our request"
        ) or (
            error.startswith("Error from server (Conflict):")
            and error.endswith("the object has been modified; please apply your changes to the latest version and try again")
        ) or (
            error.startswith(("Error from server (Invalid):", "Error from server (BadRequest):"))
            and error.endswith("testing value /metadata/resourceVersion failed: test failed")
        ):
            raise legacy_studio.LeaseVersionConflict("Studio Lease resource version changed")
    require(
        result.returncode == 0,
        f"{args[0]} {args[1]} failed, private diagnostics suppressed",
    )
    return result.stdout


def kube(*args, ns=NS, obj=None):
    data = json.dumps(obj).encode() if obj else None
    out = run(
        "kubectl", "-n", ns, "--request-timeout=30s", *args, "-o", "json", data=data
    )
    return json.loads(out) if out.strip() else None


def documents(data):
    docs = {}
    for obj in yaml.safe_load_all(data):
        if not obj:
            continue
        meta = obj["metadata"]
        key = obj["kind"], meta["name"]
        require(
            key not in docs and meta.setdefault("namespace", NS) == NS,
            "Invalid chart boundary",
        )
        require(
            not meta.get("ownerReferences") and not meta.get("finalizers"),
            "Unsafe chart ownership",
        )
        require(
            not any(
                k in meta.get("annotations", {})
                for k in ("helm.sh/hook", "argocd.argoproj.io/hook")
            ),
            "Hooks prohibited",
        )
        docs[key] = obj
    return docs


def render_source(source, values):
    chart = ROOT / source["path"]
    return documents(
        run(
            "helm",
            "template",
            source["helm"]["releaseName"],
            str(chart),
            "-n",
            NS,
            "-f",
            str(values),
        )
    )


def gemini_values():
    source = application("gemini", "0" * 40)["spec"]["source"]
    return ROOT / source["path"] / source["helm"]["valueFiles"][0]


def preview_studio(values_path, artifacts_path, *, review_path=None, plan_path=None):
    candidate = values_path.read_bytes()
    values = yaml.safe_load(candidate)
    require(
        values.get("portable") is True,
        "Expected explicitly selected portable Studio mode",
    )
    revision = run("git", "-C", str(ROOT), "rev-parse", "HEAD").decode().strip()
    gitlink = (
        run("git", "-C", str(ROOT), "ls-tree", revision, "apps/platform/gemini-studio")
        .decode()
        .split()
    )
    require(
        len(gitlink) == 4
        and gitlink[:2] == ["160000", "commit"]
        and gitlink[3] == "apps/platform/gemini-studio",
        "Missing private Studio source gitlink",
    )
    studio.verify_artifacts(values, json.loads(artifacts_path.read_text()), gitlink[2])
    desired = application("gemini", revision, portable_studio=True)
    portable = render_source(desired["spec"]["source"], values_path)
    require(candidate == values_path.read_bytes(), "Portable values changed during verification")
    studio.verify_render(portable, values)
    legacy_only, _ = studio.transition_inventory(render("gemini"), portable)
    if review_path:
        require(
            not review_path.is_relative_to(ROOT) and not plan_path.is_relative_to(ROOT),
            "Use private evidence and plan paths outside the checkout",
        )
        review = json.loads(review_path.read_text())
        saved_plan = plan_path.read_bytes()
        plan = json.loads(
            run("tofu", "-chdir=" + str(TF), "show", "-json", str(plan_path))
        )
        require(
            saved_plan == plan_path.read_bytes(),
            "Saved plan changed during verification",
        )
        studio.verify_plan(revision, review, saved_plan, plan)
        require(
            review.get("candidateSha256") == hashlib.sha256(candidate).hexdigest()
            and 0 <= time.time() - review.get("observedAt", 0) <= 300,
            "Portable values or freeze evidence differs from the reviewed release",
        )
        gateway = review["gateway"]
        endpoints = review["frozen"]["endpoints"]
        studio.verify_gateway_fence(gateway, endpoints)
        full_backup = ("Deployment", BACKUP_MONITOR) in legacy_only
        require(
            review["rollbackApplication"]
            == application(
                "gemini", review["legacyRevision"], hold_backup_monitor=full_backup
            ),
            "Rollback must use the captured legacy revision and frozen replica policy",
        )
        frozen = studio.verify_frozen(**review["frozen"], full_backup=full_backup)
        parked = {
            (item["kind"], item["metadata"]["name"]): item for item in review["legacyParking"]
        }
        require(
            set(parked) == set(legacy_only)
            and len(parked) == len(review["legacyParking"])
            and all(
                parked["PersistentVolumeClaim", name]["metadata"]["uid"] == binding[0]
                for name, binding in frozen.items()
            )
            and all(
                parked["Deployment", name]["metadata"]["uid"]
                == review["frozen"]["legacy_deployments"][name]["metadata"]["uid"]
                for kind, name in legacy_only if kind == "Deployment"
            ),
            "Parking inventory differs from the verified freeze",
        )
        for item in parked.values():
            studio.parking_patch(item, parked=True, gateway=gateway, endpoints=endpoints)
        require(
            {name: list(binding) for name, binding in frozen.items()}
            == review["originalBindings"],
            "Rollback claims differ from the pre-release inventory",
        )


def render(unit):
    source = application(unit, "0" * 40)["spec"]["source"]
    values = ROOT / source["path"] / source["helm"]["valueFiles"][0]
    if unit == "gemini":
        values = gemini_values()
    docs = render_source(source, values)
    rules = next(
        o["rules"]
        for o in yaml.safe_load_all((ARGO / "destination.yaml").read_text())
        if o["kind"] == "Role" and o["metadata"]["name"] == "argocd-adopt"
    )
    kinds = {
        "deployments": "Deployment",
        "persistentvolumeclaims": "PersistentVolumeClaim",
        "services": "Service",
        "ingresses": "Ingress",
        "serviceaccounts": "ServiceAccount",
        "configmaps": "ConfigMap",
        "networkpolicies": "NetworkPolicy",
    }
    allowed = {
        (kinds[r["resources"][0]], n)
        for r in rules
        for n in r["resourceNames"]
        if n.startswith("gemini") == (unit == "gemini")
    }
    if unit == "gemini" and not yaml.safe_load(values.read_text()).get(
        "fullBackup", {}
    ).get("enabled"):
        allowed.difference_update(BACKUP_RESOURCES)
    require(set(docs) == allowed, "Unexpected or missing chart resources")
    portable = unit == "llm-chat" and cutover.portable(docs)
    for (kind, name), obj in docs.items():
        options = (
            obj["metadata"]
            .get("annotations", {})
            .get("argocd.argoproj.io/sync-options")
        )
        if kind == "PersistentVolumeClaim":
            require(options == "Prune=false,Delete=false", "Missing PVC protection")
        else:
            require(options is None, "Resource sync overrides prohibited")
        if kind == "Deployment":
            pod = obj["spec"]["template"]["spec"]
            if name == BACKUP_MONITOR:
                require(
                    unit == "gemini"
                    and pod["nodeSelector"]
                    == {"node-role.kubernetes.io/control-plane": ""}
                    and obj["spec"]["replicas"] == 1
                    and pod.get("automountServiceAccountToken") is False,
                    "Unsafe backup monitor placement",
                )
            else:
                require(
                    portable
                    or (
                        pod["nodeSelector"].get("homelab.tfdraw.dev/worker-role")
                        == SERVICE_HOST
                        and pod["nodeSelector"].get("kubernetes.io/hostname")
                        == service_node()[0]
                    ),
                    "Worker placement changed",
                )
            for c in pod["containers"] + pod.get("initContainers", []):
                require(
                    re.fullmatch(r"[^@\s]+@sha256:[0-9a-f]{64}", c["image"]),
                    "Image must be pinned",
                )
    return docs


def release_worker(portable):
    """Only a portable deployment follows the active Chat owner."""
    return cutover.owner(kube) if portable else service_node()[0]


def backup_bootstrap_object(obj, release):
    staged = copy.deepcopy(obj)
    staged["metadata"].setdefault("annotations", {})[BACKUP_MARKER] = release
    if staged["kind"] == "Deployment":
        staged["spec"]["replicas"] = 0
    return staged


def bootstrap_full_backup(unit, before):
    resources = before["backup_bootstrap"]
    docs = render(unit)
    release = application(unit, "0" * 40)["metadata"]["name"]
    # Recheck the entire missing set before creating anything. An interrupted
    # pass can resume through the same verified, zero-replica staging state.
    for kind, name in BACKUP_RESOURCES:
        if [kind, name] in resources:
            require(
                kube("get", kind, name, "--ignore-not-found") is None,
                f"Backup bootstrap identity appeared for {name}",
            )
            kube(
                "create",
                "--dry-run=server",
                "-f",
                "-",
                obj=backup_bootstrap_object(docs[kind, name], release),
            )
    created = {}
    for kind, name in BACKUP_RESOURCES:
        if [kind, name] in resources:
            live = kube(
                "create",
                "-f",
                "-",
                obj=backup_bootstrap_object(docs[kind, name], release),
            )
            require(live["metadata"].get("uid"), "Backup bootstrap resource has no identity")
            created[kind, name] = live["metadata"]["uid"]
    return created


def stopped_backup_inventory(unit, *, query=None, stopped=True):
    """Identities of the four tracked backup objects, with the monitor stopped by default."""
    query = query or kube
    release = application(unit, "0" * 40)["metadata"]["name"]
    identities = {}
    for kind, name in BACKUP_RESOURCES:
        live = query("get", kind, name, "--ignore-not-found")
        require(live, f"Retained FullBackup rollback resource missing: {name}")
        meta = live["metadata"]
        group = live["apiVersion"].split("/")[0] if "/" in live["apiVersion"] else ""
        annotations = meta.get("annotations", {})
        require(
            meta.get("uid") and not meta.get("ownerReferences") and not meta.get("finalizers")
            and not meta.get("deletionTimestamp") and not annotations.get("meta.helm.sh/release-name")
            and not annotations.get("meta.helm.sh/release-namespace")
            and annotations.get(TRACKING) == f"{release}:{group}/{kind}:{NS}/{name}",
            f"Ambiguous retained FullBackup ownership: {name}",
        )
        fingerprint = hashlib.sha256(json.dumps(
            {key: live.get(key) for key in ("spec", "data")},
            sort_keys=True, separators=(",", ":"),
        ).encode()).hexdigest()
        identities[kind, name] = (meta["uid"], fingerprint)
        if kind == "Deployment" and stopped:
            require(
                live["spec"]["replicas"] == 0
                and not legacy_studio.nonterminal_pods(query("get", "pods", "-l", "app=" + name)["items"]),
                "Stop the backup monitor before disabling FullBackup",
            )
    return identities


def snapshot(unit, adopting, after=False, *, parked_release=False):
    """Verify retained release, API-defaulted dry run, protected identities and credentials."""
    app = application(unit, "0" * 40)
    release = app["metadata"]["name"]
    docs = render(unit)
    portable = unit == "llm-chat" and cutover.portable(docs)
    parked = None
    if portable:
        require(not adopting, "Adopt primary before portable release")
        chat_deployments = {
            name: kube("get", "deployment", name) for name in cutover.NAMES
        }
        grouped = cutover.grouped(docs["Deployment", "open-webui"])
        live_grouped = cutover.grouped(chat_deployments["open-webui"])
        first = not after and all(
            d["spec"]["template"]["spec"]["nodeSelector"]
            == {"homelab.tfdraw.dev/worker-role": "primary"}
            for d in chat_deployments.values()
        )
        require(
            (first and not grouped)
            or cutover.live_portable(chat_deployments, grouped_mode=live_grouped),
            "Ambiguous Chat placement",
        )
        if grouped or live_grouped or parked_release:
            require(
                not after or grouped == live_grouped,
                "Chat scheduling layout did not converge",
            )
            parked = cutover.parked(kube, chat_deployments)
            if grouped:
                cutover.grouped_policy(kube)
    retained = run("helm", "get", "manifest", release, "-n", NS)
    old = documents(retained)
    full_backup = set(BACKUP_RESOURCES) <= docs.keys()
    require(
        not full_backup or not adopting,
        "Adopt legacy Studio before enabling full backup",
    )
    expected_helm = docs.keys() - set(BACKUP_RESOURCES) if full_backup else docs.keys()
    require(old.keys() == expected_helm, "Retained Helm inventory differs")
    evidence = {"helm": hashlib.sha256(retained).hexdigest(), "storage": {}, "pods": {}}
    if parked:
        evidence.update(parked=parked, grouped=grouped, live_grouped=live_grouped)
    if full_backup:
        evidence["backup_bootstrap"] = []
        evidence["backup_staged"] = []
        evidence["backup_identities"] = {}
        evidence["backup_changed"] = False
    for key, obj in docs.items():
        kind, name = key
        backup_resource = full_backup and key in BACKUP_RESOURCES
        live = (
            kube("get", kind, name, "--ignore-not-found")
            if backup_resource
            else kube("get", kind, name)
        )
        if backup_resource and live is None:
            require(not after, f"Backup resource missing after synchronization: {name}")
            evidence["backup_bootstrap"].append([kind, name])
            continue
        meta = live["metadata"]
        annotations = meta.get("annotations", {})
        require(
            not meta.get("deletionTimestamp") and not meta.get("ownerReferences"),
            f"Unexpected owner for {name}",
        )
        group = obj["apiVersion"].split("/")[0] if "/" in obj["apiVersion"] else ""
        tracking = f"{release}:{group}/{kind}:{NS}/{name}"
        if backup_resource:
            require(meta.get("uid"), f"Missing FullBackup identity: {name}")
            evidence["backup_identities"][key] = meta["uid"]
            require(
                not meta.get("finalizers")
                and not annotations.get("meta.helm.sh/release-name")
                and not annotations.get("meta.helm.sh/release-namespace")
                and (
                    annotations.get(TRACKING) == tracking
                    or (
                        not after
                        and not annotations.get(TRACKING)
                        and annotations.get(BACKUP_MARKER) == release
                    )
                ),
                f"Unexpected backup ownership for {name}",
            )
            if not annotations.get(TRACKING):
                evidence["backup_staged"].append([kind, name])
                staged = backup_bootstrap_object(obj, release)
                expected = kube("apply", "--dry-run=server", "-f", "-", obj=staged)
                require(
                    live.get("spec") == expected.get("spec")
                    and live.get("data") == expected.get("data"),
                    f"Staged backup resource differs: {name}",
                )
                if kind == "Deployment":
                    require(
                        not kube("get", "pods", "-l", "app=" + name)["items"],
                        "Untracked backup monitor must stay stopped",
                    )
                continue
            expected = kube("apply", "--dry-run=server", "-f", "-", obj=obj)
            changed_backup = any(live.get(field) != expected.get(field) for field in ("spec", "data"))
            require(not after or not changed_backup, f"FullBackup resource did not converge: {name}")
            evidence["backup_changed"] |= changed_backup
        else:
            require(
                annotations.get("meta.helm.sh/release-name") == release
                and annotations.get("meta.helm.sh/release-namespace") == NS,
                f"Unexpected owner for {name}",
            )
            require(
                annotations.get(TRACKING)
                == (None if adopting and not after else tracking),
                f"Unexpected tracking for {name}",
            )
        if adopting or kind == "PersistentVolumeClaim":
            for field in ("apiVersion", "spec", "data", "automountServiceAccountToken"):
                require(
                    obj.get(field) == old[key].get(field),
                    f"Retained {field} differs for {name}",
                )
            expected = kube("apply", "--dry-run=server", "-f", "-", obj=obj)
            for field in ("spec", "data", "automountServiceAccountToken"):
                require(
                    live.get(field) == expected.get(field),
                    f"Live {field} would change for {name}",
                )
        if kind == "PersistentVolumeClaim":
            spec = live["spec"]
            volume = kube("get", "pv", spec["volumeName"])
            pv = volume["spec"]
            terms = pv["nodeAffinity"]["required"]["nodeSelectorTerms"]
            require(
                live["status"]["phase"] == volume["status"]["phase"] == "Bound"
                and spec["storageClassName"]
                == pv["storageClassName"]
                == "worker-local-retain"
                and pv["claimRef"]["uid"] == meta["uid"]
                and pv["persistentVolumeReclaimPolicy"] == "Retain"
                and all(
                    {
                        "key": "kubernetes.io/hostname",
                        "operator": "In",
                        "values": [cutover.TARGET if parked else service_node()[0]],
                    }
                    in t.get("matchExpressions", [])
                    for t in terms
                )
                and terms,
                "Unsafe storage binding",
            )
            evidence["storage"][name] = [
                meta["uid"],
                spec["volumeName"],
                volume["metadata"]["uid"],
            ]
            if parked:
                evidence["storage"]["chat_retained_binding"] = cutover.retained_binding(
                    kube
                )
        if parked and after and kind == "Service" and name in cutover.NAMES:
            require(
                live["spec"]["selector"] == obj["spec"]["selector"]
                and [p["targetPort"] for p in live["spec"]["ports"]]
                == [p["targetPort"] for p in obj["spec"]["ports"]],
                "Chat Service did not converge",
            )
        if kind == "Deployment":
            if unit == "gemini" and name in legacy_studio.NAMES:
                defaulted = kube("apply", "--dry-run=server", "-f", "-", obj=obj)
                evidence.setdefault("studio_roles", {})[name] = legacy_studio.role_snapshot(
                    live, defaulted, after=after
                )
            if parked:
                require(
                    live["metadata"]["uid"] == parked["deployments"][name],
                    "Chat Deployment identity changed",
                )
                continue
            pods = kube("get", "pods", "-l", "app=" + name)["items"]
            if unit == "gemini" and name in legacy_studio.NAMES:
                pods = legacy_studio.nonterminal_pods(pods)
            if backup_resource:
                pods = legacy_studio.nonterminal_pods(pods)
            if backup_resource and not after and live["spec"]["replicas"] == 0:
                require(not pods, "Staged backup monitor must be stopped")
                continue
            if unit == "llm-chat" and not portable:
                require(
                    cutover.OWNER
                    not in live["spec"]["template"]["spec"]["nodeSelector"],
                    "Reconcile remote writes before any return to the retained claim",
                )
            if portable and first:
                require(
                    live["spec"]["replicas"] == 0 and not pods,
                    "Drain Chat before transfer",
                )
                evidence["cutover"] = True
                continue
            worker = "talos-cp-01" if backup_resource else release_worker(portable)
            require(
                worker and (not portable or live["spec"]["replicas"] == 1),
                "Missing Chat owner",
            )
            require(
                live["status"].get("readyReplicas", 0)
                == live["spec"]["replicas"]
                == len(pods)
                > 0
                and all(
                    p["spec"]["nodeName"] == worker
                    and not p["metadata"].get("deletionTimestamp")
                    for p in pods
                ),
                f"Workload unavailable: {name}",
            )
            if backup_resource:
                require_backup_monitor_pod(kube, live, pods)
            evidence["pods"][name] = sorted(p["metadata"]["uid"] for p in pods)
    keys = (
        {
            "gemini-ghcr": [".dockerconfigjson"],
            "gemini-codec": ["token"],
            "gemini-transfer": ["token"],
            "gemini-remote": ["bucket", "config"],
        }
        if unit == "gemini"
        else {"llm-chat-secrets": ["WEBUI_SECRET_KEY", "LITELLM_MASTER_KEY"]}
    )
    if full_backup:
        for secret in ("gemini-recovery-monitor", "gemini-backup-writer"):
            keys[secret] = ["bucket", "config", "tls.crt", "tls.key"]
    if parked:
        keys["llm-chat-storage"] = ["password", "tls.crt", "tls.key", "ca.crt"]
        evidence["chat_credentials"] = {}
    for secret, names in keys.items():
        resource = kube("get", "secret", secret)
        require(
            all(resource["data"].get(k) for k in names), f"Missing inputs in {secret}"
        )
        if parked:
            meta = resource["metadata"]
            evidence["chat_credentials"][secret] = [
                meta["uid"],
                meta["resourceVersion"],
            ]
    if unit == "gemini":
        require(
            kube("get", "configmap", "gemini-federation")["data"].get("project"),
            "Federation unavailable",
        )
    return evidence


def require_backup_monitor_pod(query, deployment, pods):
    matching = {
        rs["metadata"]["uid"]
        for rs in query("get", "replicasets", "-l", "app=" + BACKUP_MONITOR)["items"]
        if legacy_studio.controlled_by(rs, "Deployment", deployment["metadata"]["uid"])
        and legacy_studio.template_fingerprint(rs["spec"]["template"])
        == legacy_studio.template_fingerprint(deployment["spec"]["template"])
    }
    require(
        len(pods) == 1 and legacy_studio.active_ready(pods[0])
        and any(legacy_studio.controlled_by(pods[0], "ReplicaSet", uid) for uid in matching),
        "Backup monitor is not owned by the exact reviewed Deployment template",
    )


def studio_web_probe(pod, path, *, drain=None):
    require(
        re.fullmatch(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?", pod)
        and ((path in ("/live", "/ready") and drain is None) or (path == "/activity" and drain)),
        "Invalid Studio web probe",
    )
    with subprocess.Popen(
        ["kubectl", "-n", NS, "port-forward", "--address=127.0.0.1",
         f"pod/{pod}", ":3001" if drain else ":3000"],
        env=child_environment(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as tunnel:
        try:
            if not select.select([tunnel.stdout], [], [], 5)[0]:
                return False
            match = re.search(rb"127\.0\.0\.1:(\d+)", tunnel.stdout.readline())
            if not match:
                return False
            connection = http.client.HTTPConnection("127.0.0.1", int(match[1]), timeout=5)
            try:
                connection.request("GET", path, headers={"X-Drain": drain} if drain else {})
                response = connection.getresponse()
                if response.status != 200:
                    return False
                if not drain:
                    return True
                sample = json.loads(response.read(1025))
                return (
                    sample.get("drained") == drain
                    and all(type(sample.get(key)) is int and sample[key] == 0
                            for key in ("runs", "pending", "background"))
                )
            except (OSError, http.client.HTTPException, ValueError, AttributeError):
                return False
            finally:
                connection.close()
        finally:
            tunnel.terminate()


def require_studio_probe(message, pod, path, *, drain=None):
    """One dropped port-forward must not strand an otherwise proven release."""
    for attempt in range(PROBE_ATTEMPTS):
        if attempt:
            time.sleep(2)
        if studio_web_probe(pod, path, drain=drain):
            return
    raise ValueError(message)


def backup(unit, directory, data):
    """Keep private recovery material outside Git. Data must be an application-consistent export."""
    require(
        not directory.is_relative_to(ROOT) and not data.is_relative_to(ROOT),
        "Use private paths outside Git",
    )
    require(
        data.is_file() and data.stat().st_size > 0,
        "Missing verified application data export",
    )
    directory.mkdir(mode=0o700)
    state = run("tofu", "-chdir=" + str(TF), "state", "pull")
    (directory / "state.json").write_bytes(state)
    release = application(unit, "0" * 40)["metadata"]["name"]
    history = kube("get", "secrets", "-l", f"owner=helm,name={release}")
    require(
        any(h["metadata"]["labels"]["status"] == "deployed" for h in history["items"]),
        "No deployed Helm revision",
    )
    (directory / "helm.json").write_text(json.dumps(history))
    with data.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    receipt = {
        "unit": unit,
        "time": time.time(),
        "state": hashlib.sha256(state).hexdigest(),
        "data": digest,
        "snapshot": snapshot(unit, True),
    }
    (directory / "receipt.json").write_text(json.dumps(receipt))


def check_backup(receipt, unit, state, before):
    require(
        receipt["unit"] == unit
        and 0 <= time.time() - receipt["time"] < 86400
        and re.fullmatch("[0-9a-f]{64}", receipt["data"])
        and receipt["state"] == hashlib.sha256(state).hexdigest()
        and receipt["snapshot"] == before,
        "Backup stale or adoption identities changed",
    )


def github(token, endpoint, *args):
    return json.loads(
        run(
            "gh",
            "api",
            f"repos/{REPO}/{endpoint}",
            *args,
            env={**child_environment(), "GH_TOKEN": token},
        )
    )


def retain(token, sha):
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    pr = event["pull_request"]
    live = github(token, "pulls/" + str(pr["number"]))
    require(
        live["state"] == "open"
        and not live["draft"]
        and live["base"]["ref"] == "main"
        and live["base"]["repo"]["full_name"] == REPO
        and event.get("action") == "labeled"
        and event.get("label", {}).get("name") == "apply"
        and event.get("sender", {}).get("login") == REPO.split("/")[0]
        and os.environ.get("GITHUB_ACTOR") == event["sender"]["login"]
        and live["head"]["repo"]["full_name"] == REPO
        and live["head"]["sha"] == pr["head"]["sha"]
        and live["merge_commit_sha"] == sha
        and "apply" in {label["name"] for label in live["labels"]},
        "Stale or unapproved apply event",
    )
    reviews = github(token, f"pulls/{pr['number']}/reviews?per_page=100")
    votes = {
        r["user"]["login"]: r["state"]
        for r in reviews
        if r["commit_id"] == live["head"]["sha"]
        and r["author_association"] in {"OWNER", "MEMBER", "COLLABORATOR"}
        and r["state"] in {"APPROVED", "DISMISSED", "CHANGES_REQUESTED"}
    }
    require(
        len(reviews) < 100
        and not any(v in {"CHANGES_REQUESTED", "DISMISSED"} for v in votes.values()),
        "Current head has an unresolved review",
    )
    # The prod environment accepts PR merge refs. Require a fresh owner
    # label event even when GitHub has no required reviewers configured.
    require(
        github(token, "environments/prod")["name"] == "prod",
        "Missing production environment",
    )
    rules = [
        github(token, "rulesets/" + str(r["id"]))
        for r in github(token, "rulesets")
        if r["target"] == "tag" and r["enforcement"] == "active"
    ]
    require(
        any(
            r["conditions"].get("ref_name")
            == {"include": ["refs/tags/homelab-release-*"], "exclude": []}
            and {"update", "deletion"} <= {v["type"] for v in r["rules"]}
            and not r.get("bypass_actors")
            for r in rules
        ),
        "Missing protected release tag ruleset",
    )
    ref = "tags/homelab-release-" + sha
    if not github(token, "git/matching-refs/" + ref):
        github(token, "git/refs", "-f", "ref=refs/" + ref, "-f", "sha=" + sha)
    require(
        github(token, "git/ref/" + ref)["object"]["sha"] == sha, "Release tag mismatch"
    )


def healthy(app, sha):
    status = app.get("status", {})
    sync = status.get("sync", {})
    operation = status.get("operationState", {})
    return (
        not app.get("operation")
        and sync.get("status") == "Synced"
        and sync.get("revision") == sha
        and status.get("health", {}).get("status") == "Healthy"
        and operation.get("phase") == "Succeeded"
        and operation.get("syncResult", {}).get("revision") == sha
    )


def healthy_studio(app, sha, *, permitted_drift=(), pruning=False):
    if healthy(app, sha):
        return True
    status = app.get("status", {})
    sync = status.get("sync", {})
    operation = status.get("operationState", {})
    resources = status.get("resources", [])
    drift = [r for r in resources if r.get("status") != "Synced" or r.get("requiresPruning")]
    return bool(
        permitted_drift and drift and not app.get("operation")
        and sync.get("status") == "OutOfSync" and sync.get("revision") == sha
        and status.get("health", {}).get("status") == "Healthy"
        and operation.get("phase") == "Succeeded"
        and operation.get("syncResult", {}).get("revision") == sha
        and all(
            r.get("namespace") == NS
            and (r.get("kind"), r.get("name")) in permitted_drift
            and r.get("status") == "OutOfSync"
            and (r.get("requiresPruning") is True if pruning else not r.get("requiresPruning"))
            for r in drift
        )
    )


def api(token, name=None, payload=None):
    """Use an authenticated localhost tunnel. Keep the Argo token out of process arguments."""
    cert = kube("get", "secret", "argocd-secret", ns="argocd")["data"]["tls.crt"]
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_verify_locations(cadata=base64.b64decode(cert).decode())
    with subprocess.Popen(
        [
            "kubectl",
            "-n",
            "argocd",
            "port-forward",
            "--address=127.0.0.1",
            "svc/argocd-server",
            ":443",
        ],
        env=child_environment(),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as proc:
        try:
            require(
                select.select([proc.stdout], [], [], 20)[0],
                "Argo CD tunnel unavailable",
            )
            port = int(re.search(rb"127.0.0.1:(\d+)", proc.stdout.readline())[1])
            with (
                socket.create_connection(("127.0.0.1", port), 30) as raw,
                context.wrap_socket(raw, server_hostname="argocd-server") as tls,
            ):
                conn = http.client.HTTPConnection("argocd-server", timeout=30)
                conn.sock = tls
                path = (
                    "/api/v1/applications/" + name
                    if name
                    else "/api/v1/session/userinfo"
                )
                conn.request(
                    "POST" if payload else "GET",
                    path + ("/sync" if payload else ""),
                    body=json.dumps(payload) if payload else None,
                    headers={
                        "Authorization": "Bearer " + token,
                        "Content-Type": "application/json",
                    },
                )
                response = conn.getresponse()
                require(
                    response.status == 200,
                    f"Argo CD request failed ({response.status})",
                )
                return json.loads(response.read())
        finally:
            proc.terminate()


def changed(unit, paths):
    source = application(unit, "0" * 40)["spec"]["source"]
    targets = {
        f"config/environments/kubernetes/homelab/{unit}-values.yaml",
        f"kubernetes/platform/main/argocd/applications/{unit}.yaml",
    }
    return any(
        path.startswith(source["path"] + "/") or path in targets for path in paths
    )


def check_release_hold(hold, run_id):
    lease = kube("get", "lease", hold["name"], ns="homelab-platform")
    require(
        lease["metadata"]["uid"] == hold["uid"]
        and lease["spec"]["holderIdentity"] == "github-" + run_id
        and hold["hosts"] == SERVICE_HOST
        and lease["metadata"]["labels"]["homelab.tfdraw.dev/power-hold"] == "true"
        and lease["metadata"]["annotations"]["homelab.tfdraw.dev/hosts"]
        == SERVICE_HOST,
        "Worker hold missing",
    )


def cutover_owns_studio():
    """True while values are portable and the reviewed cutover switch is on."""
    if not yaml.safe_load(gemini_values().read_text()).get("portable"):
        return False
    switch = gemini_values().parent / "gemini-cutover.yaml"
    require(
        switch.is_file() and yaml.safe_load(switch.read_text()).get("enabled") is True,
        "Portable Studio production sync requires a separately protected cutover",
    )
    return True


def portable_studio_paths(paths):
    return changed("gemini", paths) or any(
        path == "apps/platform/gemini-studio"
        or path == "kubernetes/platform/main/argocd/applications/gemini-portable.yaml"
        for path in paths
    )


def prepare(private, summary, credentials):
    units = transferred()
    if not units:
        return []
    # This path never synchronizes portable values. The protected cutover does.
    reserved = "gemini" in units and cutover_owns_studio()
    require(
        os.environ.get("GITHUB_ACTIONS") == "true"
        and os.environ["GITHUB_REPOSITORY"] == REPO,
        "Only trusted application CI can synchronize",
    )
    sha = os.environ["GITHUB_SHA"]
    require(
        run("git", "rev-parse", "HEAD").decode().strip() == sha,
        "Checkout revision mismatch",
    )
    hold = json.loads((private / "power-hold.json").read_text())
    check_release_hold(hold, os.environ["GITHUB_RUN_ID"])
    paths = (
        run("git", "diff", "--name-only", "-z", "HEAD^1", "HEAD").decode().split("\0")
    )
    adopting_any = any(x["actions"] == ["forget"] for x in summary)
    # Control-plane restarts leave finished Argo CD Pods behind. They serve nothing.
    pods = legacy_studio.nonterminal_pods(kube("get", "pods", ns="argocd")["items"])
    require(
        {p["metadata"]["labels"]["app.kubernetes.io/name"] for p in pods}
        == {
            "argocd-application-controller",
            "argocd-server",
            "argocd-redis",
            "argocd-repo-server",
        }
        and len(pods) == 4
        and all(
            p["spec"].get("nodeName") == "talos-cp-01"
            and not p["metadata"].get("deletionTimestamp")
            and any(
                c["type"] == "Ready" and c["status"] == "True"
                for c in p["status"]["conditions"]
            )
            for p in pods
        ),
        "Argo CD placement incomplete",
    )
    if reserved:
        state = kube(
            "get", "configmap", "gemini-portable-cutover", "--ignore-not-found",
            ns="homelab-platform",
        )
        if state and json.loads(state["data"]["state"])["stage"] == "complete":
            if portable_studio_paths(paths):
                print(
                    "This Studio release is NOT deployed by this run. After the merge, "
                    "dispatch the cutover workflow from main with operation=update",
                    file=sys.stderr,
                )
        print(
            "Gemini Studio is reserved for the protected cutover; it was not synchronized",
            file=sys.stderr,
        )
        units = [unit for unit in units if unit != "gemini"]
    pending = []
    for unit in units:
        desired = application(unit, sha)
        name = desired["metadata"]["name"]
        current = kube(
            "get", "applications.argoproj.io", name, "--ignore-not-found", ns="argocd"
        )
        adopting = any(
            x["resource"] == UNITS[unit] and x["actions"] == ["forget"] for x in summary
        )
        require(adopting == (current is None), "Ownership mismatch, freeze and recover")
        if current:
            previous = current["spec"]["source"]["targetRevision"]
            require(
                not current["metadata"].get("finalizers")
                and not current.get("operation")
                and (
                    current["spec"] == application(unit, previous)["spec"]
                    or (
                        unit == "llm-chat"
                        and current["spec"]
                        == application(unit, previous, grouped=True)["spec"]
                    )
                ),
                "Unexpected live Application policy",
            )
            if adopting_any:
                require(
                    not changed(unit, paths),
                    "Do not combine a release with another adoption",
                )
                require(
                    healthy(current, previous),
                    "Gemini must be healthy before chat transfer",
                )
                continue
            if not changed(unit, paths):
                continue
        before = snapshot(unit, adopting)
        if current and unit == "gemini":
            roles = before["studio_roles"]
            web = roles["gemini-studio"]
            source, target = web["backupMode"], web["targetBackupMode"]
            rollback = source != "disabled" and target == "disabled"
            prior_pruning = source == "disabled" and any(
                resource.get("requiresPruning")
                and (resource.get("kind"), resource.get("name")) in BACKUP_RESOURCES
                for resource in current.get("status", {}).get("resources", [])
            )
            retained = stopped_backup_inventory(unit) if rollback or prior_pruning else {}
            prior_drift = retained if prior_pruning else {("Deployment", BACKUP_MONITOR)} if rollback else ()
            retired = retained if target == "disabled" else {}
            if (
                any(role["template"] != role["targetTemplate"] for role in roles.values())
                or source != target or before.get("backup_changed")
                or before.get("backup_bootstrap") or before.get("backup_staged")
            ):
                require(
                    healthy_studio(current, previous, permitted_drift=prior_drift, pruning=prior_pruning)
                    and current["metadata"].get("uid")
                    and all(item["actions"] == ["no-op"] for item in summary),
                    "Studio Recreate release requires the reviewed previous revision and a no-op infrastructure plan",
                )
                legacy_studio.require_recreate(roles)
                before["studio_recreate"] = {
                    "app_uid": current["metadata"]["uid"], "previous": previous, "hold": hold,
                    "run_id": os.environ["GITHUB_RUN_ID"], "receipt": private / "gemini-release-fence.json",
                    "source_backup": source != "disabled", "target_backup": target != "disabled",
                    "retired_backup": retired, "prior_backup": retained,
                    "prior_drift": prior_drift, "prior_pruning": prior_pruning,
                }
            else:
                legacy_studio.require_unfenced(kube)
        if before.get("grouped"):
            desired = application(unit, sha, grouped=True)
        kube("apply", "--dry-run=server", "-f", "-", ns="argocd", obj=desired)
        if before.get("backup_bootstrap") or before.get("backup_staged"):
            require(
                all(item["actions"] == ["no-op"] for item in summary),
                "Backup bootstrap requires an empty infrastructure plan",
            )
        if before.get("cutover") or before.get("parked"):
            require(
                not pending and all(item["actions"] == ["no-op"] for item in summary),
                "The Chat migration requires an empty infrastructure plan",
            )
        if adopting:
            check_backup(
                json.loads(credentials["ARGOCD_BACKUP_RECEIPT"]),
                unit,
                run("tofu", "-chdir=" + str(TF), "state", "pull"),
                before,
            )
        pending.append((unit, desired, adopting, before))
    if not pending:
        return []
    require(
        len(pending) == 1 or not any(b.get("studio_recreate") for _, _, _, b in pending),
        "Isolate the Studio Recreate release",
    )
    require(
        len(pending) == 1 or not any(b.get("parked") for _, _, _, b in pending),
        "Isolate the parked Chat release",
    )
    require(
        len(pending) == 1
        or not any(b.get("backup_bootstrap") for _, _, _, b in pending),
        "Isolate the full backup bootstrap release",
    )
    require(
        credentials["ARGOCD_AUTH_TOKEN"] and credentials["HOMELAB_RELEASE_TOKEN"],
        "Missing release credentials",
    )
    user = api(credentials["ARGOCD_AUTH_TOKEN"])
    require(
        user.get("loggedIn") and user.get("username") == "release-ci",
        "Expected release-ci identity",
    )
    retain(credentials["HOMELAB_RELEASE_TOKEN"], sha)
    return pending


def finish(pending, token):
    for unit, desired, adopting, before in pending:
        sha = desired["spec"]["source"]["targetRevision"]
        name = desired["metadata"]["name"]
        recreate = before.get("studio_recreate")
        fence = None
        created_backup = {}
        if recreate:
            require(unit == "gemini" and not adopting and len(pending) == 1, "Unsafe Studio image release")
            with release_phase("prior-application"):
                current = kube("get", "applications.argoproj.io", name, ns="argocd")
                require(
                    current["metadata"]["uid"] == recreate["app_uid"]
                    and current["spec"] == application(unit, recreate["previous"])["spec"]
                    and healthy_studio(
                        current, recreate["previous"],
                        permitted_drift=recreate["prior_drift"], pruning=recreate["prior_pruning"],
                    ),
                    "Studio Application changed before release fencing",
                )
            with release_phase("workload-snapshot"):
                fresh = snapshot(unit, adopting)
                require(
                    fresh == {key: value for key, value in before.items() if key != "studio_recreate"},
                    "Studio workload or storage evidence changed before release fencing",
                )
                if recreate["prior_backup"]:
                    require(
                        stopped_backup_inventory(unit) == recreate["prior_backup"],
                        "Retained FullBackup identities changed before fencing",
                    )
            with release_phase("power-hold"):
                check_release_hold(recreate["hold"], recreate["run_id"])
            with release_phase("workload-ownership"):
                prior_pods = legacy_studio.verify_pods(kube, fresh["studio_roles"])
            fence = legacy_studio.begin(
                kube, recreate["receipt"], recreate["run_id"], sha,
                allow_capture=recreate["source_backup"],
            )
        if before.get("cutover"):
            require(
                unit == "llm-chat" and not adopting and len(pending) == 1,
                "Isolate the Chat transfer",
            )
            cutover.migrate(kube, run, render(unit))
        if "backup_bootstrap" in before:
            fresh = snapshot(unit, adopting)
            require(
                fresh == {key: value for key, value in before.items() if key != "studio_recreate"},
                "Backup bootstrap evidence changed",
            )
            require(
                fence or not (before["backup_bootstrap"] or before["backup_staged"]),
                "FullBackup bootstrap requires a closed Studio release fence",
            )
        if before.get("parked"):
            fresh = snapshot(unit, adopting)
            require(fresh == before, "Chat maintenance evidence changed before sync")
            if before["live_grouped"] and not before["grouped"]:
                cutover.clear_parked_pin(kube, before["parked"])
        with release_phase("argo-apply", enabled=bool(recreate)):
            kube("apply", "-f", "-", ns="argocd", obj=desired)
            live = api(token, name)
            require(
                live["spec"] == desired["spec"]
                and not live["metadata"].get("finalizers")
                and not live.get("operation"),
                "Refusing unsafe synchronization",
            )
            if fence:
                require(live["metadata"]["uid"] == recreate["app_uid"], "Studio Application identity changed")
                check_release_hold(recreate["hold"], recreate["run_id"])
                legacy_studio.wait_drained(
                    kube, fence, legacy_studio.CLOSED, allow_capture=recreate["source_backup"],
                )
        if before.get("backup_bootstrap"):
            created_backup = bootstrap_full_backup(unit, before)
        with release_phase("argo-sync-request", enabled=bool(recreate)):
            api(
                token,
                name,
                {
                    "revision": sha,
                    "prune": False,
                    "dryRun": False,
                    "syncOptions": {"items": desired["spec"]["syncPolicy"]["syncOptions"]},
                },
            )
        with release_phase("argo-sync-wait", enabled=bool(recreate)):
            deadline = time.monotonic() + 900
            while time.monotonic() < deadline:
                app = kube("get", "applications.argoproj.io", name, ns="argocd")
                operation = app.get("status", {}).get("operationState", {})
                if (
                    healthy_studio(app, sha, permitted_drift=recreate["retired_backup"], pruning=True)
                    if recreate else healthy(app, sha)
                ):
                    break
                if not app.get("operation") and operation.get("phase") in {
                    "Failed",
                    "Error",
                }:
                    raise ValueError(
                        "Argo CD sync failed, freeze releases and follow recovery procedure"
                    )
                time.sleep(5)
            else:
                raise ValueError("Timed out waiting for the pinned revision")
        if before.get("cutover"):
            cutover.activate(kube, run)
        with release_phase("post-sync-snapshot", enabled=bool(recreate)):
            if before.get("parked"):
                after = snapshot(unit, adopting, after=True, parked_release=True)
                require(
                    after["parked"] == before["parked"]
                    and after["chat_credentials"] == before["chat_credentials"],
                    "Chat maintenance fence or credential identities changed during synchronization",
                )
            else:
                after = snapshot(unit, adopting, after=True)
            require(
                after["storage"] == before["storage"] and (not adopting or before == after),
                "Identity changed during synchronization",
            )
            if fence:
                require(
                    app["metadata"]["uid"] == recreate["app_uid"]
                    and app["spec"] == desired["spec"]
                    and all(
                        after["studio_roles"][role]["uid"] == before["studio_roles"][role]["uid"]
                        and after["studio_roles"][role]["replicas"] == before["studio_roles"][role]["replicas"]
                        and after["studio_roles"][role]["node"] == before["studio_roles"][role]["node"]
                        and after["studio_roles"][role]["template"] == before["studio_roles"][role]["targetTemplate"]
                        for role in legacy_studio.NAMES
                    ),
                    "Studio release changed workload ownership, placement, or pod template intent",
                )
                reviewed_backup = before.get("backup_identities", {}) | created_backup
                require(
                    after.get("backup_identities", {}) == reviewed_backup,
                    "FullBackup resource identities changed during synchronization",
                )
                if recreate["retired_backup"]:
                    require(
                        stopped_backup_inventory(unit) == recreate["retired_backup"],
                        "FullBackup resources changed during rollback",
                    )
                new_pods = legacy_studio.verify_pods(kube, after["studio_roles"])
                require(
                    all(
                        not set(prior_pods[role]) & set(new_pods[role])
                        for role in legacy_studio.NAMES
                        if before["studio_roles"][role]["template"] != before["studio_roles"][role]["targetTemplate"]
                    ),
                    "Studio release still serves a pod from the previous template",
                )
                check_release_hold(recreate["hold"], recreate["run_id"])
                with release_phase("revision-ack"):
                    web_pod = new_pods["gemini-studio"][0]
                    verify_readiness = recreate["source_backup"] or recreate["target_backup"]
                    if verify_readiness:
                        require_studio_probe("New Studio backend /live unavailable", web_pod[0], "/live")
                    require(fence["revision"] == sha, "Studio drain token is bound to another revision")
                    # The gateway's activity probe can take two seconds. Demand
                    # an observation after any request started before ownership
                    # verification could have finished. Reuse the token so a
                    # first capture already acknowledged during Argo convergence
                    # is not repeated against the daily allowance.
                    acknowledge_after = time.time() + 5

                    def verify_revision():
                        current = kube("get", "applications.argoproj.io", name, ns="argocd")
                        require(
                            current["metadata"]["uid"] == recreate["app_uid"]
                            and current["spec"] == desired["spec"]
                            and healthy_studio(current, sha, permitted_drift=recreate["retired_backup"], pruning=True)
                            and legacy_studio.verify_pods(kube, after["studio_roles"])["gemini-studio"] == [web_pod],
                            "Reviewed Studio revision or web endpoint changed before reopening",
                        )
                        check_release_hold(recreate["hold"], recreate["run_id"])

                    def ack_check():
                        verify_revision()
                        if verify_readiness:
                            require_studio_probe(
                                "Reviewed Studio backend did not directly acknowledge the release drain",
                                web_pod[0], "/activity", drain=fence["token"],
                            )

                    def ready_check():
                        verify_revision()
                        return not verify_readiness or studio_web_probe(web_pod[0], "/ready")
                with release_phase("gateway-release"):
                    legacy_studio.finish(
                        kube, fence, after=acknowledge_after,
                        allow_capture=recreate["target_backup"], ack_check=ack_check,
                        ready_check=ready_check,
                    )
        outcome = "Healthy with stopped FullBackup resources retained" if recreate and recreate["retired_backup"] else "Synced and Healthy"
        print(f"{name} {outcome} at {sha}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("unit", choices=UNITS)
    parser.add_argument("--backup", type=Path)
    parser.add_argument("--verified-data", type=Path)
    parser.add_argument("--portable-values", type=Path)
    parser.add_argument("--portable-artifacts", type=Path)
    parser.add_argument("--portable-review", type=Path)
    parser.add_argument("--portable-plan", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    if any(
        (
            args.portable_values,
            args.portable_artifacts,
            args.portable_review,
            args.portable_plan,
        )
    ):
        if (
            args.unit != "gemini"
            or not (args.portable_values and args.portable_artifacts)
            or bool(args.portable_review) != bool(args.portable_plan)
            or args.backup
            or args.verified_data
        ):
            parser.error(
                "Portable preview requires Gemini, candidate values and private artifact metadata"
            )
        preview_studio(
            args.portable_values.resolve(),
            args.portable_artifacts.resolve(),
            review_path=(
                args.portable_review.resolve() if args.portable_review else None
            ),
            plan_path=args.portable_plan.resolve() if args.portable_plan else None,
        )
        print("Portable Studio artifact and manifest preview passed")
    elif args.backup and args.verified_data:
        backup(args.unit, args.backup.resolve(), args.verified_data.resolve())
    elif args.backup or args.verified_data:
        parser.error("Backup needs both a new private directory and a verified export")
    else:
        snapshot(args.unit, True)
        print(f"{args.unit} live Helm and storage preflight passed")
