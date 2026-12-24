"""Observations for the portable Studio cutover: preflight, probes and receipts.

Nothing here changes a workload. The database probe and `stage` are the only
functions that create objects, and both say so.
"""

import copy
import hashlib
import json
import re
import tempfile
import uuid
from datetime import datetime
from pathlib import Path

import yaml

import argocd_release as ar
import gemini_legacy_release as legacy
import gemini_portable_release as portable
from main_cluster_guard import PHYSICAL, service_node

NS = ar.NS
CONTROL = "homelab-platform"
DIGEST = re.compile("[a-f0-9]{64}")
COORDINATOR = "system:serviceaccount:homelab-platform:retained-host-coordinator"
ARGOCD = "system:serviceaccount:argocd:argocd-application-controller"
GATEWAY_SA = "system:serviceaccount:homelab-services:gemini-gateway"
DISPATCHER_SA = "system:serviceaccount:homelab-platform:gemini-dispatcher"
REPLICASET = "system:serviceaccount:kube-system:replicaset-controller"
DEPLOYMENT = "system:serviceaccount:kube-system:deployment-controller"
ROLES = ("compression", "sync")
NAMES = ("gemini-studio", "gemini-generation", "gemini-sync-owner")

# Object names and keys only. Values are never read.
PORTABLE_SECRETS = {
    (NS, "gemini-ghcr"): {".dockerconfigjson"},
    (NS, "gemini-access"): {"login"},
    (NS, "gemini-studio-database"): {"url", "ca.crt"},
    (NS, "gemini-generation-database"): {"url", "ca.crt"},
    (NS, "gemini-sync-owner-database"): {"url", "ca.crt"},
    (NS, "gemini-generation-api"): {"token"},
    (NS, "gemini-background"): {"compression", "sync"},
    (NS, "gemini-active-objects"): {"bucket", "config", "tls.crt", "tls.key"},
    (NS, "gemini-generation-active-objects"): {"bucket", "config", "tls.crt", "tls.key"},
    (NS, "gemini-portable-transfer"): {"token"},
    (NS, "gemini-portable-archive"): {"bucket", "config", "cert.pem", "key.pem"},
    (NS, "gemini-portable-mega"): {"session"},
    (CONTROL, "gemini-backlog-observer"): {"url", "ca.crt"},
}
ROLLBACK_SECRETS = {
    (NS, "gemini-codec"): {"token"},
    (NS, "gemini-transfer"): {"token"},
    (NS, "gemini-remote"): {"bucket", "config"},
}
# Legacy full backup needs these again after a rollback.
BACKUP_SECRETS = {
    (NS, "gemini-recovery-monitor"): {"bucket", "config", "tls.crt", "tls.key"},
    (NS, "gemini-backup-writer"): {"bucket", "config", "tls.crt", "tls.key"},
}
CONFIGMAPS = {
    "gemini-generation-federation": {"project", "adc.json"},
    "gemini-federation": {"project"},
}

# Runs in the gateway Pod: the only client the closed Studio Service still has.
_REQUEST = """
import os, json, urllib.request, urllib.error
def call(path, headers):
    request = urllib.request.Request("http://127.0.0.1:8080" + path, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, b""
login = os.environ["STUDIO_LOGIN"]
owner = {"tailscale-user-login": login}
"""
DEMAND = _REQUEST + """
print(json.dumps({"status": call("/api/images/library?limit=1", {**owner, "x-studio-action": "1"})[0]}))
"""
OWNER_ACCESS = _REQUEST + """
denied = [call("/api/chats", headers)[0] for headers in (
    {}, {"tailscale-user-login": "not-the-owner@invalid"},
    {**owner, "tailscale-user-tags": "tag:preflight"})]
root = call("/", owner)[0]
library_status, body = call("/api/images/library?limit=1", owner)
library = json.loads(body) if library_status == 200 else {}
image = None
if library.get("items"):
    name = urllib.request.quote(library["items"][0]["fileName"], safe="")
    image = call("/api/images/library/" + name, owner)[0]
chats, cursor, chat_status = 0, None, 200
while chat_status == 200:
    query = "?cursor=" + cursor if cursor else ""
    chat_status, body = call("/api/chats" + query, owner)
    if chat_status != 200:
        break
    page = json.loads(body)
    chats, cursor = chats + len(page["chats"]), page.get("nextCursor")
    if not cursor:
        break
print(json.dumps({"denied": denied, "owner": [root, library_status, chat_status],
                  "chats": chats, "images": library.get("totalCount"), "image": image}))
"""

PROBE_QUERY = """
SELECT json_build_object(
 'generation', (SELECT generation FROM gemini.catalog_clock WHERE singleton)::int,
 'revisions', (SELECT count(*)::int FROM gemini.catalog_revisions),
 'receipts', (SELECT count(*)::int FROM gemini.catalog_receipts),
 'receipt', (SELECT result FROM gemini.catalog_receipts
             WHERE operation = 'migration.baseline' AND idempotency_key = 'v1'),
 'projections', (SELECT count(*)::int FROM gemini.gallery_projection),
 'jobs', (SELECT count(*)::int FROM gemini.jobs),
 'jobEvents', (SELECT count(*)::int FROM gemini.job_events),
 'advancedJobs', (SELECT count(*)::int FROM gemini.jobs WHERE state <> 'queued' OR attempt <> 0),
 'generationRequests', (SELECT count(*)::int FROM gemini.image_generation_requests)
                     + (SELECT count(*)::int FROM gemini.chat_generation_requests),
 'owner', (SELECT generation IS NOT NULL FROM gemini.studio_owner WHERE singleton),
 'ownerHistory', (SELECT count(*)::int FROM gemini.studio_owner_history),
 'megaHandoff', (SELECT handoff_initialized FROM gemini.mega_ownership WHERE singleton),
 'megaOwned', (SELECT owner_token IS NOT NULL FROM gemini.mega_ownership WHERE singleton),
 'backlogView', to_regclass('gemini.background_backlog') IS NOT NULL
) AS report
"""
PROBE_SCRIPT = """
const { Client } = require('pg');
const { readFileSync } = require('fs');
(async () => {
  const client = new Client({
    connectionString: process.env.STUDIO_DATABASE_URL,
    ssl: { rejectUnauthorized: true, ca: readFileSync('/database/ca.crt', 'utf8') },
    connectionTimeoutMillis: 10000, statement_timeout: 10000,
  });
  await client.connect();
  try {
    await client.query('BEGIN TRANSACTION READ ONLY');
    const { rows } = await client.query(QUERY);
    console.log(JSON.stringify(rows[0].report));
  } finally { await client.end(); }
})().catch(error => { console.log(JSON.stringify({ error: String(error.code || 'unavailable') })); process.exit(1); });
"""


def require(condition, message):
    if not condition:
        raise ValueError(message)


def failures(results):
    return [f"{name}: {problem}" for name, problem in results if problem is not None]


def node_ready(node):
    return bool(
        node
        and not node.get("spec", {}).get("unschedulable")
        and any(
            c["type"] == "Ready" and c["status"] == "True"
            for c in node.get("status", {}).get("conditions", [])
        )
    )


# Templates.

def template_intent(deployment):
    """The fields a release decides, without API defaults or coordinator state."""
    pod = deployment["spec"]["template"]["spec"]

    def env(entry):
        source = copy.deepcopy(entry.get("valueFrom"))
        if source and "fieldRef" in source:
            source["fieldRef"].pop("apiVersion", None)
        return [entry["name"], entry.get("value") or None, source]

    def volume(item):
        kind = next(k for k in item if k != "name")
        source = item[kind] or {}
        name = source.get("claimName") or source.get("secretName") or source.get("name")
        return [item["name"], kind, name]

    return json.loads(json.dumps({
        "containers": [
            {
                "name": c["name"], "image": c["image"],
                "command": c.get("command"), "args": c.get("args"),
                "env": [env(e) for e in c.get("env", [])],
                "mounts": [
                    [m["name"], m["mountPath"], m.get("subPath")]
                    for m in c.get("volumeMounts", [])
                ],
            }
            for c in pod["containers"]
        ],
        "volumes": [volume(v) for v in pod.get("volumes", [])],
        "selector": pod.get("nodeSelector", {}),
        "account": pod.get("serviceAccountName"),
        "strategy": deployment["spec"].get("strategy", {}).get("type"),
    }))


def require_intent(live, expected):
    require(
        template_intent(live) == expected,
        f"{live['metadata']['name']} does not have the recorded legacy template",
    )


def require_portable(live, want):
    name = want["metadata"]["name"]
    actual, target = template_intent(live), template_intent(want)
    for intent in (actual, target):
        intent["selector"].pop("kubernetes.io/hostname", None)
    require(
        not any(kind in ("persistentVolumeClaim", "hostPath") for _, kind, _ in actual["volumes"]),
        f"Portable {name} still mounts a claim or host path",
    )
    require(actual == target, f"Live {name} differs from the reviewed portable template")


# Retained full backup objects.

def observe_backup(cutover):
    """Legacy full backup mode and the four backup objects, before anything changes.

    Returns (False, None) when the objects never existed. A partial or foreign
    set is refused. Turned off, the retained monitor must already be stopped.
    """
    web = cutover.kube("get", "deployment", "gemini-studio")
    full_backup = legacy.backup_mode(web["spec"]) != "disabled"
    if not full_backup and not any(cutover.get(*key) for key in ar.BACKUP_RESOURCES):
        return False, None
    inventory = ar.stopped_backup_inventory("gemini", query=cutover.kube, stopped=False)
    monitor = cutover.kube("get", "deployment", ar.BACKUP_MONITOR)
    replicas = monitor["spec"]["replicas"]
    require(
        replicas == (1 if full_backup else 0),
        "The backup monitor replicas do not match the legacy full backup setting",
    )
    return full_backup, {
        "objects": {f"{kind}/{name}": list(value) for (kind, name), value in inventory.items()},
        "replicas": replicas,
        "template": template_intent(monitor),
    }


def verify_backup(cutover, record, *, stopped):
    """The four retained objects are still exactly the recorded ones."""
    inventory = ar.stopped_backup_inventory("gemini", query=cutover.kube, stopped=stopped)
    for (kind, name), (uid, fingerprint) in inventory.items():
        recorded_uid, recorded = record["objects"][f"{kind}/{name}"]
        # A Deployment spec carries its replica count; its template is compared below.
        require(
            uid == recorded_uid and (kind == "Deployment" or fingerprint == recorded),
            f"Retained backup object changed: {kind} {name}",
        )
    require(
        template_intent(cutover.kube("get", "deployment", ar.BACKUP_MONITOR)) == record["template"],
        "The backup monitor does not have the recorded template",
    )


def template_hashes(config):
    return {
        role: hashlib.sha256(config["data"][role + ".json"].encode()).hexdigest()
        for role in ROLES
    }


def candidate_values(values):
    """The reviewed pins rendered in portable mode, before portable is committed."""
    return {
        **values, "portable": True, "migration": False, "compact": False,
        "expose": False, "syncEnabled": False, "megaCmd": False,
        # Full claim backup is a legacy feature; the chart refuses it in portable mode.
        "fullBackup": {**values.get("fullBackup", {}), "enabled": False, "incremental": False},
    }


def render_portable(revision, values):
    source = ar.application("gemini", revision, portable_studio=True)["spec"]["source"]
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "values.yaml"
        path.write_text(yaml.safe_dump(values))
        return ar.render_source(source, path)


def verify_release(cutover, values, artifacts, revision):
    """The merged portable release renders safely and matches its private build."""
    require(values.get("portable") is True and values.get("portableRelease"),
            "Commit the reviewed portable values first")
    portable.verify_render(render_portable(revision, values), values)
    verify_build(cutover, values, artifacts)


def verify_build(cutover, values, artifacts):
    require(artifacts, "Supply the private studio-release.json receipt")
    gitlink = cutover.run(
        "git", "-C", str(ar.ROOT), "ls-tree", "HEAD", "apps/platform/gemini-studio"
    ).decode().split()
    require(len(gitlink) == 4 and gitlink[0] == "160000", "Missing Studio gitlink")
    portable.verify_artifacts(values, artifacts, gitlink[2])


# Database.

def probe_objects(name, image):
    labels = {"app": name}
    return (
        {
            "apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
            "metadata": {"name": name, "namespace": NS},
            "spec": {
                "podSelector": {"matchLabels": labels},
                "policyTypes": ["Ingress", "Egress"], "ingress": [],
                "egress": [
                    {
                        "to": [{"namespaceSelector": {"matchLabels": {
                            "kubernetes.io/metadata.name": "kube-system"}}}],
                        "ports": [{"port": 53, "protocol": "UDP"}, {"port": 53, "protocol": "TCP"}],
                    },
                    {
                        "to": [{"ipBlock": {"cidr": "0.0.0.0/0", "except": [
                            "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                            "169.254.0.0/16", "100.64.0.0/10"]}}],
                        "ports": [{"port": 5432}],
                    },
                ],
            },
        },
        {
            "apiVersion": "v1", "kind": "Pod",
            "metadata": {"name": name, "namespace": NS, "labels": labels},
            "spec": {
                "restartPolicy": "Never", "activeDeadlineSeconds": 120,
                "automountServiceAccountToken": False,
                "imagePullSecrets": [{"name": "gemini-ghcr"}],
                "nodeSelector": {"kubernetes.io/hostname": service_node()[0]},
                "securityContext": {
                    "runAsNonRoot": True, "runAsUser": 1000,
                    "seccompProfile": {"type": "RuntimeDefault"},
                },
                "containers": [{
                    "name": "probe", "image": image, "workingDir": "/app",
                    "command": ["node", "-e", PROBE_SCRIPT.replace("QUERY);", json.dumps(PROBE_QUERY) + ");")],
                    "env": [{"name": "STUDIO_DATABASE_URL", "valueFrom": {
                        "secretKeyRef": {"name": "gemini-studio-database", "key": "url"}}}],
                    "volumeMounts": [{"name": "database", "mountPath": "/database", "readOnly": True}],
                    "resources": {
                        "requests": {"cpu": "50m", "memory": "96Mi"},
                        "limits": {"cpu": "500m", "memory": "256Mi"},
                    },
                    "securityContext": {
                        "allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                        "capabilities": {"drop": ["ALL"]},
                    },
                }],
                "volumes": [{"name": "database", "secret": {
                    "secretName": "gemini-studio-database",
                    "items": [{"key": "ca.crt", "path": "ca.crt"}]}}],
            },
        },
    )


def database_probe(cutover, image):
    """Create one short-lived read-only Pod, read counts, and delete it."""
    name = "gemini-cutover-probe-" + uuid.uuid4().hex[:10]
    created = []
    try:
        for obj in probe_objects(name, image):
            current = cutover.kube("create", "-f", "-", obj=obj)
            created.append((obj["kind"], current["metadata"]["uid"]))

        def finished():
            pod = cutover.kube("get", "pod", name)
            require(pod["metadata"]["uid"] == created[-1][1], "Probe Pod changed")
            return pod["status"].get("phase") in ("Succeeded", "Failed") and pod

        pod = cutover.wait(finished, "Database probe did not finish", timeout=150, interval=3)
        require(pod["status"]["phase"] == "Succeeded", "Database probe could not read the schema")
        return json.loads(cutover.run("kubectl", "-n", NS, "logs", name))
    finally:
        for kind, uid in reversed(created):
            current = cutover.get(kind, name)
            if current and current["metadata"]["uid"] == uid:
                cutover.run("kubectl", "-n", NS, "delete", kind, name,
                            "--wait=true", "--timeout=60s")


def destination_virgin(report):
    return (
        not any(report[k] for k in (
            "generation", "revisions", "receipts", "projections", "jobs", "jobEvents",
            "generationRequests", "owner", "ownerHistory", "megaHandoff", "megaOwned",
        ))
        and report["backlogView"] is True
    )


def writes_since_baseline(report):
    """Anything portable holds that the frozen legacy claims do not."""
    receipt = report.get("receipt")
    if not receipt:
        return not destination_virgin({**report, "megaHandoff": False})
    return bool(
        report["generation"] != receipt["catalogChanges"]
        or report["revisions"] != receipt["catalogChanges"]
        or report["jobs"] != receipt["jobs"]
        or report["jobEvents"] != report["jobs"]
        or report["advancedJobs"]
        or report["generationRequests"]
    )


def validate_publication_record(record):
    digests = {"sourceDigest", "stageDigest", "writerFenceDigest",
               "recoveryProofDigest", "rollbackProofDigest"}
    counts = {"catalogChanges", "chats", "images", "jobs"}
    require(
        isinstance(record, dict) and set(record) == digests | counts | {"version"}
        and record["version"] == 1
        and all(isinstance(record[k], str) and DIGEST.fullmatch(record[k]) for k in digests)
        and all(type(record[k]) is int and record[k] >= 0 for k in counts)
        and record["catalogChanges"] == record["chats"] + record["images"] > 0,
        "Invalid publication record",
    )


def verify_receipt(report, record):
    receipt = report.get("receipt")
    require(receipt and report["receipts"] == 1, "No completed catalog publication receipt")
    require(
        all(receipt[k] == record[k] for k in
            ("sourceDigest", "stageDigest", "catalogChanges", "chats", "images", "jobs")),
        "The stored receipt differs from the reviewed publication",
    )
    require(
        not writes_since_baseline(report)
        and receipt["generation"] == str(record["catalogChanges"])
        and report["projections"] <= record["images"]
        and not report["owner"] and not report["ownerHistory"] and not report["megaOwned"]
        and report["backlogView"] is True,
        "The publication is no longer parked: something wrote after it",
    )


def verify_export(export, state, report, now):
    """A reviewed statement that the later writes are preserved outside legacy."""
    fields = {
        "version", "cutoverId", "sinceCatalogGeneration", "throughCatalogGeneration",
        "jobs", "jobEvents", "generationRequests", "exportSha256", "reviewedAt",
        "reviewer", "legacyWillNotContainLaterWrites",
    }
    require(isinstance(export, dict) and set(export) == fields, "Invalid export manifest")
    require(
        export["version"] == 1
        and export["cutoverId"] == state["id"]
        and isinstance(export["exportSha256"], str) and DIGEST.fullmatch(export["exportSha256"])
        and isinstance(export["reviewer"], str) and export["reviewer"].strip()
        and export["legacyWillNotContainLaterWrites"] is True
        and type(export["reviewedAt"]) in (int, float)
        and 0 <= now - export["reviewedAt"] <= 86400,
        "Invalid or stale export manifest",
    )
    require(
        export["sinceCatalogGeneration"] == state["baseline"]["generation"]
        and export["throughCatalogGeneration"] == report["generation"]
        and all(export[k] == report[k] for k in ("jobs", "jobEvents", "generationRequests")),
        "The export does not cover the current portable records",
    )


# Permissions and admission, always as the real service accounts.

def can(cutover, user, verb, resource, *, group="", name=None, namespace=NS, subresource=None):
    attributes = {"verb": verb, "resource": resource, "group": group}
    for key, value in (("name", name), ("namespace", namespace), ("subresource", subresource)):
        if value:
            attributes[key] = value
    groups = ["system:authenticated", "system:serviceaccounts",
              "system:serviceaccounts:" + user.split(":")[2]]
    review = cutover.kube("create", "-f", "-", obj={
        "apiVersion": "authorization.k8s.io/v1", "kind": "SubjectAccessReview",
        "spec": {"user": user, "groups": groups, "resourceAttributes": attributes},
    })
    require(
        review["status"].get("allowed") is True,
        f"{user.split(':')[-1]} may not {verb} {resource}/{name or '*'}",
    )


def permissions():
    """(label, user, rules) for every identity that acts during the cutover."""
    def rule(verb, resource, group="", name=None, namespace=NS):
        return {"verb": verb, "resource": resource, "group": group,
                "name": name, "namespace": namespace}

    deployments = [rule("patch", "deployments", "apps", n) for n in NAMES]
    lease = rule("patch", "leases", "coordination.k8s.io", "gemini-gateway")
    return (
        ("coordinator", COORDINATOR,
         [*deployments, lease,
          *(rule("patch", "nodes", name=node, namespace=None) for node, _ in PHYSICAL.values())]),
        ("gateway", GATEWAY_SA,
         [rule("get", "leases", "coordination.k8s.io", "gemini-gateway"), lease]),
        ("argocd", ARGOCD, [
            *deployments,
            *(rule("patch", "services", "", n) for n in NAMES),
            *(rule("patch", "networkpolicies", "networking.k8s.io", n) for n in NAMES),
            rule("patch", "serviceaccounts", "", "gemini-sync-owner"),
            rule("patch", "configmaps", "", "gemini-background-jobs"),
        ]),
        ("dispatcher", DISPATCHER_SA, [
            rule("create", "jobs", "batch"),
            rule("get", "configmaps", "", "gemini-background-jobs"),
            rule("get", "localqueues", "kueue.x-k8s.io", "homelab-background"),
            rule("list", "workloads", "kueue.x-k8s.io"),
        ]),
    )


def dry_run(cutover, user, obj):
    cutover.run(
        "kubectl", "-n", NS, "--request-timeout=30s", "create", "--dry-run=server",
        "--as=" + user, "-f", "-", "-o", "name", data=json.dumps(obj).encode(),
    )


def controller_reference(kind, obj):
    return {
        "apiVersion": "apps/v1", "kind": kind, "name": obj["metadata"]["name"],
        "uid": obj["metadata"]["uid"], "controller": True,
    }


def live_replicaset(cutover, name):
    """The newest ReplicaSet of a live Deployment, or None before its first sync."""
    deployment = cutover.get("deployment", name)
    if not deployment:
        return None
    owned = [
        item for item in cutover.kube("get", "replicasets")["items"]
        if any(
            owner.get("controller") and owner["uid"] == deployment["metadata"]["uid"]
            for owner in item["metadata"].get("ownerReferences", [])
        )
    ]
    return max(
        owned, default=None,
        key=lambda item: int(item["metadata"]["annotations"]["deployment.kubernetes.io/revision"]),
    )


def replicaset_from(deployment):
    """The ReplicaSet shape the Deployment controller submits to admission."""
    template = copy.deepcopy(deployment["spec"]["template"])
    app = deployment["metadata"]["name"]
    template["metadata"]["labels"]["pod-template-hash"] = "preflight"
    return {
        "apiVersion": "apps/v1", "kind": "ReplicaSet",
        "metadata": {
            "name": app + "-preflight", "namespace": NS,
            "labels": template["metadata"]["labels"],
            "ownerReferences": [controller_reference(
                "Deployment", {"metadata": {"name": app, "uid": str(uuid.uuid4())}},
            )],
        },
        "spec": {
            "replicas": 1, "template": template,
            "selector": {"matchLabels": {"app": app, "pod-template-hash": "preflight"}},
        },
    }


def pod_from(deployment, replicaset):
    """The Pod shape the ReplicaSet controller submits to admission.

    Kueue looks the owner up, so the ReplicaSet must exist.
    """
    template = deployment["spec"]["template"]
    app = deployment["metadata"]["name"]
    spec = copy.deepcopy(template["spec"])
    if template["metadata"]["labels"].get("kueue.x-k8s.io/queue-name"):
        spec["schedulingGates"] = [{"name": "kueue.x-k8s.io/admission"}]
    return {
        "apiVersion": "v1", "kind": "Pod",
        "metadata": {
            "name": app + "-preflight", "namespace": NS,
            "labels": template["metadata"]["labels"],
            "ownerReferences": [controller_reference("ReplicaSet", replicaset)],
        },
        "spec": spec,
    }


def job_from(config, role):
    job = json.loads(config["data"][role + ".json"])
    job["metadata"].update(name=f"gemini-{role}-preflight", namespace=NS)
    job["metadata"]["labels"].update({
        "homelab.tfdraw.dev/producer": "gemini-dispatcher",
        "homelab.tfdraw.dev/gemini-role": role,
    })
    return job


def require_coordinator(cutover):
    dep = cutover.kube("get", "deployment", "retained-host-coordinator", ns=CONTROL)
    require(dep.get("status", {}).get("readyReplicas") == 1, "Coordinator is not ready")
    for name in NAMES:
        can(cutover, COORDINATOR, "patch", "deployments", group="apps", name=name)


def start_patch(deployment):
    """The coordinator's start patch, which admission matches field by field."""
    annotations = {
        **deployment["spec"]["template"]["metadata"].get("annotations", {}),
        "homelab.tfdraw.dev/gemini-owner-generation": str(uuid.uuid4()),
        "homelab.tfdraw.dev/gemini-previous-generation": "",
    }
    return [
        {"op": "add", "path": "/spec/template/metadata/annotations", "value": annotations},
        {"op": "add", "path": "/spec/template/spec/nodeSelector/kubernetes.io~1hostname",
         "value": service_node()[0]},
        {"op": "add", "path": "/spec/replicas", "value": 1},
    ]


def dry_run_startup(cutover):
    """The coordinator's first start patch and the Pods it causes."""
    for name in NAMES:
        deployment = cutover.kube("get", "deployment", name)
        cutover.run(
            "kubectl", "-n", NS, "--request-timeout=30s", "patch", "deployment", name,
            "--dry-run=server", "--as=" + COORDINATOR, "--type=json", "-p",
            json.dumps(start_patch(deployment)), "-o", "name",
        )
        replicaset = live_replicaset(cutover, name)
        require(replicaset, name + " has no ReplicaSet yet")
        dry_run(cutover, REPLICASET, pod_from(deployment, replicaset))


def dry_run_jobs(cutover, config):
    for role in ROLES:
        dry_run(cutover, DISPATCHER_SA, job_from(config, role))


def quantity(value):
    match = re.fullmatch(r"([0-9.]+)([a-zA-Z]*)", str(value))
    require(match, "Unknown resource quantity")
    units = {"": 1, "n": 1e-9, "u": 1e-6, "m": 1e-3, "k": 1e3, "M": 1e6, "G": 1e9,
             "T": 1e12, "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40}
    require(match[2] in units, "Unknown resource quantity")
    return float(match[1]) * units[match[2]]


def pod_requests(spec, resource):
    def one(container):
        return quantity(container.get("resources", {}).get("requests", {}).get(resource, 0))

    return max(
        sum(one(c) for c in spec.get("containers", [])),
        max((one(c) for c in spec.get("initContainers", [])), default=0),
    )


def check_capacity(cutover, docs):
    """Studio and its largest background Job fit on each worker on its own."""
    pods = cutover.kube("get", "pods", "-A")["items"]
    studio = {*NAMES, "gemini-compression", "gemini-sync"}
    jobs = [json.loads(docs["ConfigMap", "gemini-background-jobs"]["data"][r + ".json"]) for r in ROLES]
    short = []
    for node_name, _ in PHYSICAL.values():
        node = cutover.get("node", node_name)
        require(node, f"Missing node {node_name}")
        require(
            node["metadata"].get("labels", {}).get("homelab.tfdraw.dev/stateless-compute") == "true",
            f"{node_name} is not in the stateless pool",
        )
        others = [
            p["spec"] for p in pods
            if p["spec"].get("nodeName") == node_name
            and p.get("status", {}).get("phase") not in ("Succeeded", "Failed")
            and not (p["metadata"]["namespace"] == NS
                     and p["metadata"].get("labels", {}).get("app") in studio)
        ]
        for resource in ("cpu", "memory", "ephemeral-storage"):
            needed = sum(
                pod_requests(docs["Deployment", n]["spec"]["template"]["spec"], resource)
                for n in NAMES
            ) + max(pod_requests(j["spec"]["template"]["spec"], resource) for j in jobs)
            free = quantity(node["status"]["allocatable"].get(resource, 0)) - sum(
                pod_requests(s, resource) for s in others
            )
            if needed > free:
                short.append(f"{node_name} {resource}")
    require(not short, "Portable Studio does not fit: " + ", ".join(short))


def object_keys(cutover, namespace, kind, name):
    output = cutover.run(
        "kubectl", "-n", namespace, "--request-timeout=30s", "get", kind, name,
        "-o", 'go-template={{range $key, $value := .data}}{{$key}}{{"\\n"}}{{end}}',
    )
    return set(output.decode().split())


def preflight(cutover, *, values_path, artifacts, token="", database_probe=True):
    """Run every check and report every failure."""
    results = []

    def check(name, function):
        try:
            function()
        except Exception as error:
            problem = str(error) if isinstance(error, ValueError) else (
                f"could not be observed ({type(error).__name__})"
            )
            results.append((name, problem))
        else:
            results.append((name, None))

    context = {}

    def switch():
        from gemini_cutover import load_switch
        load_switch()

    def render():
        revision = cutover.revision()
        values = candidate_values(yaml.safe_load(Path(values_path).read_text()))
        require(values.get("portableRelease"), "Commit the reviewed portableRelease pins and requests")
        docs = render_portable(revision, values)
        portable.verify_render(docs, values)
        context.update(values=values, docs=docs, revision=revision)

    def artifacts_match():
        verify_build(cutover, context.get("values") or {}, artifacts)

    def identity():
        review = cutover.kube("create", "-f", "-", obj={
            "apiVersion": "authentication.k8s.io/v1", "kind": "SelfSubjectReview"})
        require(
            "system:masters" in review["status"]["userInfo"].get("groups", []),
            "Admission only lets system:masters or Argo CD create queued Deployments",
        )

    check("release identity", identity)
    check("switch file", switch)
    check("portable render", render)

    def backup_disabled():
        values = yaml.safe_load(Path(values_path).read_text())
        backup = values.get("fullBackup") or {}
        require(
            not values.get("portable")
            or not (backup.get("enabled") or backup.get("incremental")),
            "Committed portable values still enable full backup; set fullBackup.enabled "
            "and fullBackup.incremental to false",
        )

    check("full backup off in portable values", backup_disabled)
    check("image pins, gitlink and build receipt", artifacts_match)

    for (namespace, name), keys in {**PORTABLE_SECRETS, **ROLLBACK_SECRETS}.items():
        def secret(namespace=namespace, name=name, keys=keys):
            missing = keys - object_keys(cutover, namespace, "secret", name)
            require(not missing, "missing keys " + ", ".join(sorted(missing)))
        check(f"secret {namespace}/{name}", secret)
    for name, keys in CONFIGMAPS.items():
        def configmap(name=name, keys=keys):
            missing = keys - object_keys(cutover, NS, "configmap", name)
            require(not missing, "missing keys " + ", ".join(sorted(missing)))
        check("configmap " + name, configmap)

    for label, user, rules in permissions():
        for item in rules:
            rule = dict(item)
            verb, resource = rule.pop("verb"), rule.pop("resource")
            check(f"RBAC {label} {verb} {resource}/{rule['name'] or '*'}",
                  lambda user=user, verb=verb, resource=resource, rule=rule:
                  can(cutover, user, verb, resource, **rule))

    def gateway_policy():
        source = (ar.ROOT / "controllers/homelab-capacity/src/homelab_capacity/gateway.py").read_bytes()
        require(b"gemini-studio-portable" in source, "Gateway source lacks the portable policy")
        dep = cutover.kube("get", "deployment", "gemini-gateway")
        annotations = dep["spec"]["template"]["metadata"].get("annotations", {})
        require(
            annotations.get("checksum/code") == hashlib.sha256(source).hexdigest(),
            "The live gateway does not run the reviewed gateway code",
        )
        require(
            cutover.gateway_policy() in ("gemini-studio", "gemini-studio-portable"),
            "The live gateway has no settled Studio policy",
        )

    check("gateway policy", gateway_policy)

    def coordinator():
        dep = cutover.kube("get", "deployment", "retained-host-coordinator", ns=CONTROL)
        require(dep.get("status", {}).get("readyReplicas") == 1, "Coordinator is not ready")
        values = yaml.safe_load(
            (ar.gemini_values().parent / "coordinator-values.yaml").read_text()
        )
        require(
            dep["spec"]["template"]["spec"]["containers"][0]["image"] == values["coordinator"]["image"],
            "The live coordinator is not the pinned image",
        )

    check("coordinator", coordinator)

    for name in ("homelab-interactive", "homelab-background"):
        def queue(name=name):
            obj = cutover.kube("get", "localqueues.kueue.x-k8s.io", name)
            require(
                any(c["type"] == "Active" and c["status"] == "True"
                    for c in obj.get("status", {}).get("conditions", [])),
                "LocalQueue is not active",
            )
        check("queue " + name, queue)
    for name in NAMES:
        def admission(name=name):
            require("docs" in context, "The portable render failed")
            deployment = context["docs"]["Deployment", name]
            dry_run(cutover, DEPLOYMENT, replicaset_from(deployment))
            # A role that was never synced has no owner for its Pod to name. The
            # activation repeats the Pod check once the stopped objects exist.
            replicaset = live_replicaset(cutover, name)
            if replicaset:
                dry_run(cutover, REPLICASET, pod_from(deployment, replicaset))
        check("admission dry run " + name, admission)

    def background():
        config = cutover.get("configmap", "gemini-background-jobs")
        require(config, "Run operation=stage to create the inert Job templates")
        require("docs" in context, "The portable render failed")
        require(
            config["data"] == context["docs"]["ConfigMap", "gemini-background-jobs"]["data"],
            "Staged Job templates differ from the reviewed render",
        )
        context["config"] = config

    check("staged Job templates", background)
    for role in ROLES:
        def job(role=role):
            require("config" in context, "Job templates are not staged")
            dry_run(cutover, DISPATCHER_SA, job_from(context["config"], role))
        check(f"admission dry run {role} Job", job)

    def dispatcher():
        settings = cutover.dispatcher_settings()
        cron = cutover.get("cronjob", "gemini-dispatcher", ns=CONTROL)
        require(settings and cron, "Deploy the idle dispatcher first")
        require(
            "config" in context
            and settings.get("templateUID") == context["config"]["metadata"]["uid"]
            and settings.get("templateSha256") == template_hashes(context["config"])
            and settings.get("studioRevision") == context["values"]["portableRelease"]["sourceRevision"],
            "Dispatcher settings do not pin the staged templates",
        )
        require(cutover.dispatcher_idle(), "Keep every dispatcher cap at zero before the window")
        # It runs every minute and succeeds only after reading the backlog database.
        succeeded = cron.get("status", {}).get("lastSuccessfulTime")
        require(
            succeeded and cutover.clock() - datetime.fromisoformat(succeeded).timestamp() < 600,
            "The dispatcher has not read the backlog in the last ten minutes",
        )

    check("idle dispatcher", dispatcher)

    def capacity():
        require("docs" in context, "The portable render failed")
        check_capacity(cutover, context["docs"])

    check("capacity on each worker", capacity)

    def database():
        require(database_probe, "NOT VERIFIED: rerun with the database probe enabled")
        require("values" in context, "The portable render failed")
        report = cutover.database(context["values"]["portableRelease"]["images"]["web"])
        require(report.get("backlogView") is True, "Schema migrations are incomplete")
        state = cutover.load()
        if state and state.get("publication_digest"):
            require(report.get("receipt"), "The verified publication receipt is gone")
        else:
            require(
                destination_virgin(report) or (
                    report.get("receipt") and not writes_since_baseline(report)
                ),
                "The destination is neither empty nor a parked publication",
            )

    check("database schema and publication state", database)

    def retained_backup():
        state = cutover.load()
        if state and state["stage"] not in ("holding", "rolled-back"):
            return
        full_backup, record = observe_backup(cutover)
        if not record:
            return
        # A rollback synchronizes legacy, and legacy full backup needs its identities.
        groups = {"Deployment": ("deployments", "apps"), "Service": ("services", ""),
                  "NetworkPolicy": ("networkpolicies", "networking.k8s.io"),
                  "ConfigMap": ("configmaps", "")}
        for kind, name in ar.BACKUP_RESOURCES:
            resource, group = groups[kind]
            can(cutover, ARGOCD, "patch", resource, group=group, name=name)
        for (namespace, name), keys in (BACKUP_SECRETS if full_backup else {}).items():
            missing = keys - object_keys(cutover, namespace, "secret", name)
            require(not missing, f"{name} is missing keys " + ", ".join(sorted(missing)))

    check("retained backup objects", retained_backup)

    def legacy_app():
        state = cutover.load()
        app = cutover.kube("get", "applications.argoproj.io", "homelab-gemini-studio", ns="argocd")
        if state and state["stage"] not in ("holding", "rolled-back"):
            return
        revision = app["spec"]["source"]["targetRevision"]
        require(app["spec"] == ar.application("gemini", revision)["spec"], "Legacy Application policy drifted")
        full_backup, record = observe_backup(cutover)
        require(
            ar.healthy_studio(
                app, revision, pruning=True,
                permitted_drift=ar.BACKUP_RESOURCES if record and not full_backup else (),
            ),
            "Legacy Application is not healthy at its revision",
        )
        cutover.run("git", "-C", str(ar.ROOT), "cat-file", "-e", revision + "^{commit}")

    check("rollback revision", legacy_app)
    check("rollback claims", cutover.bindings)

    def legacy_images():
        values = yaml.safe_load(ar.gemini_values().read_text())
        state = cutover.load()
        if state and state["stage"] not in ("holding", "rolled-back"):
            return
        for name, key in (("gemini-studio", "web"), ("gemini-compression", "compression"),
                          ("gemini-sync", "sync")):
            dep = cutover.kube("get", "deployment", name)
            require(
                dep["spec"]["template"]["spec"]["containers"][0]["image"] == values["images"][key],
                f"Legacy image pin for {name} differs from the live workload",
            )

    check("rollback images", legacy_images)

    if token:
        def release_identity():
            user = cutover.api(token)
            require(user.get("username") == "release-ci", "Expected release-ci identity")
        check("release-ci token", release_identity)
    return results


def stage(cutover):
    """Create the two inert objects the dispatcher and Argo CD need in advance."""
    values = candidate_values(yaml.safe_load(ar.gemini_values().read_text()))
    docs = render_portable(cutover.revision(), values)
    portable.verify_render(docs, values)
    cutover.run("kubectl", "-n", NS, "apply", "-f", str(ar.ARGO / "destination-gemini-portable.yaml"))
    config = docs["ConfigMap", "gemini-background-jobs"]
    live = cutover.get("configmap", "gemini-background-jobs")
    if not live:
        cutover.kube("create", "-f", "-", obj=config)
    elif live["data"] != config["data"]:
        require(
            ar.TRACKING not in live["metadata"].get("annotations", {}),
            "Argo CD owns different Job templates",
        )
        cutover.patch("configmap", live, [
            {"op": "replace", "path": "/data", "value": config["data"]},
            {"op": "add", "path": "/metadata/annotations", "value": config["metadata"]["annotations"]},
        ])
