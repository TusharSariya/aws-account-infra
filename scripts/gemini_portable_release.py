"""Validate a staged Studio release and its protected handoff evidence."""

import hashlib
import json
import re
import time

import yaml

ROLES = {"web", "generation", "compression", "sync"}
DEPLOYMENTS = {
    "gemini-studio": "web",
    "gemini-generation": "generation",
    "gemini-sync-owner": "sync",
}
LEGACY = {"gemini-studio", "gemini-compression", "gemini-sync"}
CLAIMS = {"gemini-data", "gemini-catalog"}
NS = "homelab-services"
OWNER = "homelab.tfdraw.dev/gemini-studio-owner"
POOL = "homelab.tfdraw.dev/stateless-compute"
IMAGE = "ghcr.io/tusharsariya/gemini-studio"
SOURCE = "TusharSariya/googleCloudAgentPlatformStudio"
REVISION_KEY = "homelab.tfdraw.dev/studio-source-revision"
JOB_CONFIG = "gemini-background-jobs"
SHA = re.compile(r"[a-f0-9]{40}")
DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
RUNTIME_POINTERS = [
    "/spec/replicas",
    "/spec/template/spec/nodeSelector/kubernetes.io~1hostname",
    "/spec/template/metadata/annotations/homelab.tfdraw.dev~1gemini-owner-generation",
    "/spec/template/metadata/annotations/homelab.tfdraw.dev~1gemini-previous-generation",
]


def expect(condition, reason):
    if not condition:
        raise ValueError(reason)


def verify_policy(legacy, portable):
    expect(
        legacy["metadata"] == portable["metadata"]
        and {k: v for k, v in legacy["spec"].items() if k != "ignoreDifferences"}
        == {k: v for k, v in portable["spec"].items() if k != "ignoreDifferences"}
        and not portable.get("operation"),
        "Portable policy must retain the existing Application ownership and sync policy",
    )
    desired = portable["spec"]["ignoreDifferences"]
    expect(
        len(desired) == len(DEPLOYMENTS)
        and {r["name"] for r in desired} == set(DEPLOYMENTS)
        and all(
            r
            == {
                "group": "apps",
                "kind": "Deployment",
                "name": r["name"],
                "namespace": NS,
                "jsonPointers": RUNTIME_POINTERS,
            }
            for r in desired
        ),
        "Portable drift rules must be scoped to coordinator-owned fields",
    )


def verify_artifacts(values, evidence, gitlink):
    release = values["portableRelease"]
    source = release["sourceRevision"]
    pins, roles = release["images"], evidence["roles"]
    expect(
        SHA.fullmatch(source)
        and evidence.get("version") == 1
        and evidence.get("sourceRepository") == SOURCE
        and evidence.get("sourceRef") == "refs/heads/homelab/kubernetes"
        and evidence.get("workflow") == ".github/workflows/homelab.yml"
        and evidence.get("image") == IMAGE
        and evidence["sourceRevision"] == source == gitlink
        and type(evidence["runId"]) is int
        and evidence["runId"] > 0
        and type(evidence.get("runAttempt")) is int
        and evidence["runAttempt"] > 0
        and evidence["anonymousPullDenied"] is True,
        "Portable artifacts require matching source, trusted build evidence and anonymous pull denial",
    )
    expect(
        roles.keys() == pins.keys() == ROLES and len(set(pins.values())) == len(ROLES),
        "Expected four distinct artifacts from the same private release",
    )
    for role, image in pins.items():
        digests = roles[role]
        expect(
            set(digests)
            == {"indexDigest", "manifestDigest", "configDigest", "provenanceDigest"}
            and all(DIGEST.fullmatch(digest) for digest in digests.values())
            and image == f"{IMAGE}@{digests['indexDigest']}",
            "Portable role pin differs from verified private build metadata",
        )


def verify_render(docs, values):
    expected = (
        {("Deployment", name) for name in DEPLOYMENTS}
        | {("Service", name) for name in DEPLOYMENTS}
        | {("ServiceAccount", "gemini-studio"), ("ServiceAccount", "gemini-sync-owner")}
        | {("ConfigMap", JOB_CONFIG)}
        | {("NetworkPolicy", name) for name in set(DEPLOYMENTS) | LEGACY}
    )
    expect(set(docs) == expected, "Unexpected portable inventory")
    release = values["portableRelease"]
    for name, role in DEPLOYMENTS.items():
        obj = docs["Deployment", name]
        spec = obj["spec"]
        pod = spec["template"]["spec"]
        expect(
            obj["metadata"]["annotations"].get(REVISION_KEY)
            == release["sourceRevision"]
            and spec["replicas"] == 0
            and spec["strategy"] == {"type": "Recreate"}
            and pod["nodeSelector"] == {OWNER: "true", POOL: "true"}
            and not pod.get("nodeName")
            and not pod.get("hostNetwork")
            and not pod.get("hostPID")
            and not pod.get("hostIPC")
            and pod.get("serviceAccountName") == name
            and pod["automountServiceAccountToken"] is False
            and len(pod["containers"]) == 1
            and pod["containers"][0]["image"] == release["images"][role]
            and not pod.get("initContainers")
            and all(
                not set(v) & {"persistentVolumeClaim", "hostPath"}
                for v in pod["volumes"]
            ),
            "Unsafe portable Deployment placement, identity or artifact",
        )
        if role != "sync":
            container = pod["containers"][0]
            expect(
                {"name": "STUDIO_REQUIRE_OWNER_FENCE", "value": "1"} in container["env"]
                and pod["priorityClassName"] == "homelab-nonpreempting"
                and all(
                    labels["kueue.x-k8s.io/queue-name"] == "homelab-interactive"
                    and labels["kueue.x-k8s.io/priority-class"] == "homelab-interactive"
                    for labels in (
                        obj["metadata"]["labels"],
                        spec["template"]["metadata"]["labels"],
                    )
                ),
                "Missing portable foreground admission or ownership fence",
            )
    config = docs["ConfigMap", JOB_CONFIG]
    expect(
        config["metadata"]["annotations"].get(REVISION_KEY)
        == release["sourceRevision"],
        "Job templates differ from the portable source revision",
    )
    for role in ("compression", "sync"):
        job = json.loads(config["data"][role + ".json"])
        spec = job["spec"]
        pod = spec["template"]["spec"]
        expect(
            job == yaml.safe_load(config["data"][role + ".yaml"])
            and job["apiVersion"] == "batch/v1"
            and job["kind"] == "Job"
            and job["metadata"]
            == {
                "labels": {
                    "app": "gemini-" + role,
                    "kueue.x-k8s.io/queue-name": "homelab-background",
                    "kueue.x-k8s.io/priority-class": "homelab-compute",
                }
            }
            and spec["template"]["metadata"]["labels"] == {"app": "gemini-" + role}
            and spec["suspend"] is True
            and spec["parallelism"] == spec["completions"] == 1
            and spec["backoffLimit"] == 0
            and spec["activeDeadlineSeconds"] == 600
            and spec["ttlSecondsAfterFinished"] == 900
            and pod["nodeSelector"] == {POOL: "true"}
            and pod["serviceAccountName"] == "gemini-" + role
            and pod["priorityClassName"] == "homelab-nonpreempting"
            and pod["restartPolicy"] == "Never"
            and pod["automountServiceAccountToken"] is False
            and len(pod["containers"]) == 1
            and pod["containers"][0]["image"] == release["images"][role]
            and not pod.get("initContainers")
            and pod["volumes"] == [{"name": "tmp", "emptyDir": {"sizeLimit": "512Mi"}}],
            "Unsafe portable background Job template",
        )


def verify_plan(head, reviewed, saved_plan, plan, now=None):
    """Check evidence from the protected path, after current GitHub authorization."""
    if now is None:
        now = time.time()
    expect(
        SHA.fullmatch(head)
        and reviewed["head"] == head
        and 0 <= now - reviewed["reviewedAt"] <= 3600
        and reviewed["planSha256"] == hashlib.sha256(saved_plan).hexdigest()
        and plan.get("complete") is True
        and plan.get("errored") is False
        and all(
            item["change"]["actions"] == ["no-op"]
            for field in ("resource_changes", "resource_drift")
            for item in plan.get(field, [])
        )
        and all(
            change["actions"] == ["no-op"]
            for change in plan.get("output_changes", {}).values()
        ),
        "Expected a fresh, reviewed empty plan for the current release",
    )


def verify_frozen(legacy_deployments, pods, endpoints, claims, volumes):
    """Return stable rollback claim/PV identities to compare after sync."""
    expect(
        set(legacy_deployments) == LEGACY
        and all(d["spec"]["replicas"] == 0 for d in legacy_deployments.values())
        and not pods
        and not endpoints,
        "Legacy writers or gateway endpoints remain after the freeze",
    )
    expect(set(claims) == CLAIMS, "Expected both protected legacy claims")
    bindings = {}
    for name, claim in claims.items():
        meta, spec = claim["metadata"], claim["spec"]
        volume = volumes[spec["volumeName"]]
        pv = volume["spec"]
        expect(
            meta["name"] == name
            and claim["status"]["phase"] == volume["status"]["phase"] == "Bound"
            and not meta.get("deletionTimestamp")
            and not volume["metadata"].get("deletionTimestamp")
            and meta["annotations"].get("helm.sh/resource-policy") == "keep"
            and meta["annotations"].get("argocd.argoproj.io/sync-options")
            == "Prune=false,Delete=false"
            and spec["storageClassName"]
            == pv["storageClassName"]
            == "worker-local-retain"
            and pv["persistentVolumeReclaimPolicy"] == "Retain"
            and all(
                pv["claimRef"].get(key) == value
                for key, value in {
                    "uid": meta["uid"],
                    "name": name,
                    "namespace": NS,
                }.items()
            )
            and volume["metadata"]["name"] == spec["volumeName"],
            "A legacy rollback claim or volume is unsafe",
        )
        bindings[name] = (meta["uid"], spec["volumeName"], volume["metadata"]["uid"])
    expect(
        len({binding[1] for binding in bindings.values()}) == len(CLAIMS),
        "Duplicate rollback volume",
    )
    return bindings
