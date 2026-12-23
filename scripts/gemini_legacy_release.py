"""Fence legacy Studio admission during the protected Recreate image release."""

import json
import math
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime

NAMES = ("gemini-studio", "gemini-compression", "gemini-sync")
NS = "homelab-services"
GATEWAY = "gemini-gateway"
OPEN = {"app": GATEWAY}
CLOSED = {"homelab.tfdraw.dev/gemini-cutover": "closed"}
DRAIN = "homelab.tfdraw.dev/chat-drain"
STATUS = "homelab.tfdraw.dev/chat-status"
ACK = "homelab.tfdraw.dev/chat-startup-ack"
ACTIVE = "homelab.tfdraw.dev/active"
PHASES = frozenset({
    "tofu-apply", "state-validation", "application-release", "prior-application",
    "workload-snapshot", "power-hold", "workload-ownership", "gateway-observation",
    "gateway-claim", "gateway-drain", "gateway-route-close",
    "gateway-route-closed", "argo-apply", "argo-sync-request", "argo-sync-wait",
    "post-sync-snapshot", "gateway-release",
})


@contextmanager
def release_phase(phase, *, enabled=True):
    if phase not in PHASES:
        raise ValueError("Unknown application release phase")
    if not enabled:
        yield
        return
    print(f"Application release phase {phase} started", file=sys.stderr, flush=True)
    try:
        yield
    except Exception:
        print(f"Application release phase {phase} failed", file=sys.stderr, flush=True)
        raise


class LeaseVersionConflict(ValueError):
    """The API explicitly rejected a Lease compare-and-swap."""


def expect(condition, message):
    if not condition:
        raise ValueError(message)


def template_images(spec):
    return {c["name"]: c["image"] for c in spec["template"]["spec"]["containers"]}


def role_snapshot(deployment, desired, *, after):
    spec, meta = deployment["spec"], deployment["metadata"]
    actual, target = template_images(spec), template_images(desired["spec"])
    if actual != target:
        expect(
            desired["spec"]["strategy"]["type"] == "Recreate"
            and desired["spec"]["replicas"] == spec["replicas"]
            and desired["spec"]["template"]["spec"]["nodeSelector"]
            == spec["template"]["spec"]["nodeSelector"],
            "Studio release must preserve the legacy Recreate strategy, placement and replica counts",
        )
    if after:
        expect(actual == target, "Studio Recreate image pins did not converge")
    return {
        "uid": meta["uid"],
        "replicas": spec["replicas"],
        "strategy": spec["strategy"]["type"],
        "node": spec["template"]["spec"]["nodeSelector"]["kubernetes.io/hostname"],
        "images": actual,
        "target": target,
    }


def require_recreate(roles):
    expect(
        set(roles) == set(NAMES)
        and roles["gemini-studio"]["replicas"] == roles["gemini-sync"]["replicas"] == 1
        and all(
            r["replicas"] > 0 and r["strategy"] == "Recreate" for r in roles.values()
        )
        and len({r["node"] for r in roles.values()}) == 1,
        "Studio image release requires the existing legacy single sync owner and Recreate workloads",
    )


def controlled_by(obj, kind, uid):
    refs = obj["metadata"].get("ownerReferences", [])
    return [
        r["uid"] for r in refs if r.get("controller") and r.get("kind") == kind
    ] == [uid]


def verify_pods(kube, roles):
    """Prove the serving pods come from the same three reviewed Deployments."""
    require_recreate(roles)
    for name, role in roles.items():
        selector = ("-l", "app=" + name)
        pods = nonterminal_pods(kube("get", "pods", *selector)["items"])
        parents = {
            rs["metadata"]["uid"]
            for rs in kube("get", "replicasets", *selector)["items"]
            if controlled_by(rs, "Deployment", role["uid"])
        }
        expect(
            len(pods) == role["replicas"]
            and all(
                any(controlled_by(pod, "ReplicaSet", uid) for uid in parents)
                and pod["spec"].get("nodeName") == role["node"]
                and not pod["metadata"].get("deletionTimestamp")
                and active_ready(pod)
                and all(
                    {c["name"]: c["image"] for c in pod["spec"]["containers"]}.get(name)
                    == image
                    for name, image in role["images"].items()
                )
                for pod in pods
            ),
            "Studio image release found ambiguous or non-ready workload ownership",
        )
        if name != "gemini-compression":
            expect(
                kube("get", "service", name)["spec"]["selector"] == {"app": name}
                and serving_endpoints(kube, name)
                == [pod_identity(pods[0]["metadata"])],
                "Studio backend Service has an ambiguous endpoint",
            )


def ready(obj):
    return any(
        c["type"] == "Ready" and c["status"] == "True"
        for c in obj.get("status", {}).get("conditions", [])
    )


def active_ready(pod):
    return pod.get("status", {}).get("phase") == "Running" and ready(pod)


def pod_identity(meta):
    return meta["name"], meta["uid"]


def proven_terminal(pod):
    status = pod.get("status", {})
    if status.get("phase") not in {"Succeeded", "Failed"} or any(
        c.get("type") == "Ready" and c.get("status") != "False"
        for c in status.get("conditions", [])
    ):
        return False
    if not all(pod.get("metadata", {}).get(field) for field in ("name", "uid")):
        return False
    spec = pod.get("spec", {})
    if not spec.get("containers"):
        return False
    for container_key in ("containers", "initContainers", "ephemeralContainers"):
        expected = {c["name"] for c in spec.get(container_key, [])}
        statuses = status.get(container_key.removesuffix("s") + "Statuses", [])
        if {c.get("name") for c in statuses} != expected or len(statuses) != len(
            expected
        ):
            return False
        for container in statuses:
            state = container.get("state", {})
            terminated = state.get("terminated")
            if (
                set(state) != {"terminated"}
                or not isinstance(terminated, dict)
                or type(terminated.get("exitCode")) is not int
                or terminated.get("reason") == "ContainerStatusUnknown"
            ):
                return False
    return True


def nonterminal_pods(pods):
    return [pod for pod in pods if not proven_terminal(pod)]


def renewed(lease, now):
    try:
        spec = lease["spec"]
        renew = datetime.fromisoformat(spec["renewTime"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return None
    if spec.get("leaseDurationSeconds") == 30 and 0 <= now - renew <= 30:
        return renew
    return None


def serving_endpoints(kube, name):
    slices = kube("get", "endpointslices", "-l", "kubernetes.io/service-name=" + name)[
        "items"
    ]
    values = []
    for item in slices:
        for ep in item.get("endpoints") or []:
            ref = ep.get("targetRef", {})
            expect(
                ep.get("conditions", {}).get("ready") is True
                and ep.get("conditions", {}).get("terminating") is not True
                and ref.get("kind") == "Pod"
                and ref.get("namespace") == NS
                and ref.get("uid")
                and ref.get("name"),
                "Studio Service has unverifiable endpoint identity",
            )
            values.append(pod_identity(ref))
    return values


def observe(kube):
    lease = kube("get", "lease", GATEWAY)
    service = kube("get", "service", GATEWAY)
    pods = nonterminal_pods(kube("get", "pods", "-l", "app=" + GATEWAY)["items"])
    owner = lease["spec"].get("holderIdentity")
    expect(
        len(pods) == 1
        and owner == pods[0]["metadata"]["uid"]
        and pods[0]["metadata"].get("name")
        and not pods[0]["metadata"].get("deletionTimestamp")
        and active_ready(pods[0])
        and all(
            obj["metadata"].get("name") == GATEWAY
            and obj["metadata"].get("namespace") == NS
            and obj["metadata"].get("uid")
            and not obj["metadata"].get("deletionTimestamp")
            for obj in (lease, service)
        )
        and renewed(lease, time.time()) is not None,
        "Studio gateway Lease owner, renewal or Service identity is ambiguous",
    )
    return lease, service, pod_identity(pods[0]["metadata"])


def identity(lease, service, owner):
    return {
        "lease": lease["metadata"]["uid"],
        "service": service["metadata"]["uid"],
        "owner": owner[1],
        "owner_name": owner[0],
    }


def drained(lease, token, after, now):
    annotations = lease["metadata"]["annotations"]
    try:
        renew = renewed(lease, now)
        sample = json.loads(annotations[STATUS])
        at = sample["at"]
        return (
            annotations.get(ACK) == token
            and annotations.get(ACTIVE) == "0"
            and renew is not None
            and after <= renew
            and type(at) in (int, float)
            and math.isfinite(at)
            and after <= at <= renew
            and now - at <= 20
            and sample.get("drained") == token
            and all(
                type(sample.get(k)) is int and sample[k] == 0
                for k in ("runs", "pending", "background")
            )
        )
    except (KeyError, TypeError, ValueError):
        return False


def guarded_patch(kube, kind, obj, ops):
    meta = obj["metadata"]
    patch = [
        {"op": "test", "path": "/metadata/uid", "value": meta["uid"]},
        {
            "op": "test",
            "path": "/metadata/resourceVersion",
            "value": meta["resourceVersion"],
        },
        *ops,
    ]
    return kube("patch", kind, GATEWAY, "--type=json", "-p", json.dumps(patch))


def change_selector(kube, service, previous, target):
    guarded_patch(
        kube,
        "service",
        service,
        [
            {"op": "test", "path": "/spec/selector", "value": previous},
            {"op": "replace", "path": "/spec/selector", "value": target},
        ],
    )


def wait_drained(kube, fence, selector, *, after=None, timeout=180):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        lease, service, owner = observe(kube)
        expect(
            identity(lease, service, owner) == fence["identity"]
            and lease["metadata"]["annotations"].get(DRAIN) == fence["token"]
            and service["spec"]["selector"] == selector,
            "Studio release fence changed; retain its power hold and inspect",
        )
        expected_endpoints = [] if selector == CLOSED else [owner]
        if (
            drained(
                lease,
                fence["token"],
                fence["issued"] if after is None else after,
                time.time(),
            )
            and serving_endpoints(kube, GATEWAY) == expected_endpoints
        ):
            return lease, service
        time.sleep(2)
    raise ValueError(
        "Studio gateway did not acknowledge a fresh zero-work drain; fence retained"
    )


def begin(kube, receipt, run_id):
    with release_phase("gateway-observation"):
        lease, service, owner = observe(kube)
        annotations = lease["metadata"]["annotations"]
        original_drain = (DRAIN in annotations, annotations.get(DRAIN))
        expect(
            original_drain in {(False, None), (True, "")}
            and service["spec"]["selector"] == OPEN
            and serving_endpoints(kube, GATEWAY) == [owner],
            "Studio gateway already has a fence or unverified routing",
        )
    token = f"parked:gemini-release:{run_id}:{uuid.uuid4()}"
    fence = {
        "identity": identity(lease, service, owner),
        "token": token,
        "issued": time.time(),
    }
    with release_phase("gateway-claim"):
        with receipt.open("x") as stream:
            json.dump(fence, stream)
        path = "/metadata/annotations/" + DRAIN.replace("/", "~1")
        rejected_version = None
        for attempt in range(3):
            lease, service, owner = observe(kube)
            annotations = lease["metadata"]["annotations"]
            version = lease["metadata"]["resourceVersion"]
            expect(
                identity(lease, service, owner) == fence["identity"]
                and (DRAIN in annotations, annotations.get(DRAIN)) == original_drain
                and version != rejected_version
                and service["spec"]["selector"] == OPEN
                and serving_endpoints(kube, GATEWAY) == [owner],
                "Studio gateway identity, drain or routing changed before claim",
            )
            try:
                guarded_patch(kube, "lease", lease, [
                    {"op": "test", "path": "/spec/holderIdentity", "value": owner[1]},
                    {"op": "add", "path": path, "value": token},
                ])
            except LeaseVersionConflict:
                if attempt == 2:
                    raise
                rejected_version = version
            else:
                break
    with release_phase("gateway-drain"):
        _, service = wait_drained(kube, fence, OPEN)
    with release_phase("gateway-route-close"):
        change_selector(kube, service, OPEN, CLOSED)
    with release_phase("gateway-route-closed"):
        wait_drained(kube, fence, CLOSED)
    return fence


def finish(kube, fence, after):
    # The Service is still fenced if clearing the Lease succeeds but reopening is interrupted.
    lease, service = wait_drained(kube, fence, CLOSED, after=after)
    path = "/metadata/annotations/" + DRAIN.replace("/", "~1")
    guarded_patch(
        kube,
        "lease",
        lease,
        [
            {"op": "test", "path": path, "value": fence["token"]},
            {"op": "replace", "path": path, "value": ""},
        ],
    )
    lease, service, owner = observe(kube)
    expect(
        identity(lease, service, owner) == fence["identity"]
        and lease["metadata"]["annotations"].get(DRAIN) == ""
        and service["spec"]["selector"] == CLOSED,
        "Studio gateway identity changed during cleanup; routing remains closed",
    )
    change_selector(kube, service, CLOSED, OPEN)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        lease, service, owner = observe(kube)
        expect(
            identity(lease, service, owner) == fence["identity"]
            and not lease["metadata"]["annotations"].get(DRAIN)
            and service["spec"]["selector"] == OPEN,
            "Studio gateway ownership changed during reopening; keep the release hold",
        )
        if serving_endpoints(kube, GATEWAY) == [owner]:
            return
        time.sleep(2)
    raise ValueError("Studio gateway endpoints did not converge; keep the release hold")
