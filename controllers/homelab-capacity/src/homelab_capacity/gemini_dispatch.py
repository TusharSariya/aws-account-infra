"""One bounded Gemini producer pass, independent of worker power and application Pods."""

import copy
import hashlib
import json
import os
import re
import ssl
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

from .aging import ADMISSION_GATE
from .aging_native import GATE_ANNOTATION, LANES
from .feasibility import available_budget, excess, podset_requests

NAMESPACE = "homelab-services"
CONTROL = "homelab-platform"
QUEUE_GROUP = "/apis/kueue.x-k8s.io/v1beta2"
JOBS = f"/apis/batch/v1/namespaces/{NAMESPACE}/jobs"
CONFIG = f"/api/v1/namespaces/{NAMESPACE}/configmaps/gemini-background-jobs"
GRANT_PATH = f"/api/v1/namespaces/{NAMESPACE}/configmaps/homelab-native-aging-grant"
STATE = f"/api/v1/namespaces/{CONTROL}/configmaps/gemini-dispatcher-state"
LOCAL_QUEUE = f"{QUEUE_GROUP}/namespaces/{NAMESPACE}/localqueues/homelab-background"
CLUSTER_QUEUE = f"{QUEUE_GROUP}/clusterqueues/homelab-compute"
WORKLOADS = f"{QUEUE_GROUP}/namespaces/{NAMESPACE}/workloads"
ADMISSION = "/apis/admissionregistration.k8s.io/v1"
POLICY = ADMISSION + "/validatingadmissionpolicies/homelab-gemini-job-admission"
BINDING = ADMISSION + "/validatingadmissionpolicybindings/homelab-gemini-job-admission"
PRODUCER = "homelab.tfdraw.dev/producer"
ROLE = "homelab.tfdraw.dev/gemini-role"
PRODUCER_NAME = "gemini-dispatcher"
ROLES = ("compression", "sync")
INTENT_DEADLINE = 180
MAX_WAIT_AGE = 300
DB_VIEW = "SELECT coalesce(json_agg(t ORDER BY role), '[]'::json) FROM gemini.background_backlog t"


class DispatcherBlocked(RuntimeError):
    pass


class APIError(RuntimeError):
    def __init__(self, status, retry_after=0):
        self.status = status
        self.retry_after = retry_after
        super().__init__(f"Kubernetes rejected dispatcher request ({status})")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Kubernetes:
    def __init__(self):
        credentials = Path("/var/run/secrets/kubernetes.io/serviceaccount")
        self.token = (credentials / "token").read_text().strip()
        tls = ssl.create_default_context(cafile=str(credentials / "ca.crt"))
        self.client = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=tls),
            _NoRedirect(),
        )

    def request(self, path, method="GET", body=None):
        request = urllib.request.Request(
            "https://kubernetes.default.svc" + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
            method=method,
        )
        try:
            with self.client.open(request, timeout=5) as response:
                return json.loads(response.read(2 * 1024 * 1024))
        except urllib.error.HTTPError as exc:
            value = exc.headers.get("Retry-After", "")
            retry_after = (
                min(int(value), 900) if re.fullmatch(r"[0-9]{1,5}", value) else 0
            )
            raise APIError(exc.code, retry_after) from None


def sample_backlog(secret_dir=Path("/observe"), *, run=subprocess.run):
    url = urllib.parse.urlsplit((secret_dir / "url").read_text().strip())
    if (
        url.scheme != "postgresql"
        or not url.hostname
        or not url.hostname.endswith(".pooler.supabase.com")
        or url.port != 5432
        or url.path != "/postgres"
        or url.query
        or url.fragment
        or not re.fullmatch(
            r"gemini_(prod|sandbox)_backlog\.[a-z0-9]+", url.username or ""
        )
        or not url.password
    ):
        raise DispatcherBlocked("Invalid scoped backlog observer connection")
    result = run(
        ["psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-c", DB_VIEW],
        capture_output=True,
        text=True,
        check=False,
        timeout=8,
        env={
            "PATH": os.defpath,
            "PGHOST": url.hostname,
            "PGPORT": "5432",
            "PGDATABASE": "postgres",
            "PGUSER": url.username,
            "PGPASSWORD": urllib.parse.unquote(url.password),
            "PGSSLMODE": "verify-full",
            "PGSSLROOTCERT": str(secret_dir / "ca.crt"),
            "PGCONNECT_TIMEOUT": "4",
            "PGOPTIONS": "-c statement_timeout=4000 -c default_transaction_read_only=on",
        },
    )
    if result.returncode or len(result.stdout) > 16_384:
        raise DispatcherBlocked("Backlog observer unavailable")
    return json.loads(result.stdout)


def timestamp(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise DispatcherBlocked("Backlog or Job time lacks timezone")
    return parsed.timestamp()


def validate_sample(rows, now):
    if len(rows) != len(ROLES) or {row["role"] for row in rows} != set(ROLES):
        raise DispatcherBlocked("Incomplete backlog sample")
    observed = {timestamp(row["sampled_at"]) for row in rows}
    if len(observed) != 1 or not -5 <= now - observed.pop() <= 30:
        raise DispatcherBlocked("Stale backlog sample")
    numbers = (
        "runnable",
        "active_leases",
        "delayed",
        "pending_retries",
        "oldest_pending_seconds",
    )
    if any(
        type(row[field]) is not int or row[field] < 0
        for row in rows
        for field in numbers
    ):
        raise DispatcherBlocked("Invalid backlog counters")
    return {row["role"]: row for row in rows}


def active(obj):
    return obj["spec"].get("stopPolicy", "None") == "None" and any(
        condition["type"] == "Active" and condition["status"] == "True"
        for condition in obj.get("status", {}).get("conditions", [])
    )


def verify_admission(policy, binding):
    spec, bind = policy["spec"], binding["spec"]
    selector = spec.get("matchConstraints", {}).get("namespaceSelector", {})
    namespace_match = any(
        entry.get("key") == "kubernetes.io/metadata.name"
        and entry.get("operator") == "In"
        and NAMESPACE in entry.get("values", [])
        for entry in selector.get("matchExpressions", [])
    )
    job_match = any(
        "batch" in rule.get("apiGroups", [])
        and "v1" in rule.get("apiVersions", [])
        and "jobs" in rule.get("resources", [])
        and "CREATE" in rule.get("operations", [])
        for rule in spec.get("matchConstraints", {}).get("resourceRules", [])
    )
    if (
        spec.get("failurePolicy") != "Fail"
        or bind.get("policyName") != "homelab-gemini-job-admission"
        or "Deny" not in bind.get("validationActions", [])
        or bind.get("matchResources")
        or not namespace_match
        or not job_match
    ):
        raise DispatcherBlocked("Gemini Job admission guard is unavailable")


def reviewed_template(obj, role, config):
    name = "gemini-" + role
    raw = obj["data"][role + ".json"]
    if hashlib.sha256(raw.encode()).hexdigest() != config["templateSha256"][role]:
        raise DispatcherBlocked("Job template differs from reviewed bytes")
    job = json.loads(raw)
    spec, pod = job["spec"], job["spec"]["template"]
    labels = job["metadata"]["labels"]
    containers = pod["spec"]["containers"]
    script, batch_key = (
        ("cluster/worker.ts", "STUDIO_CODEC_BATCH_MAX")
        if role == "compression"
        else ("cluster/sync-worker.ts", "STUDIO_SYNC_BATCH_MAX")
    )
    if (
        job["apiVersion"] != "batch/v1"
        or job["kind"] != "Job"
        or "name" in job["metadata"]
        or job["metadata"].get("generateName")
        or labels.get("app") != name
        or labels.get("kueue.x-k8s.io/queue-name") != "homelab-background"
        or labels.get("kueue.x-k8s.io/priority-class") != "homelab-compute"
        or spec.get("suspend") is not True
        or spec.get("backoffLimit") != 0
        or (spec.get("parallelism"), spec.get("completions")) != (1, 1)
        or spec.get("activeDeadlineSeconds") != 600
        or spec.get("ttlSecondsAfterFinished") != 900
        or pod["spec"].get("restartPolicy") != "Never"
        or pod["spec"].get("automountServiceAccountToken") is not False
        or pod["spec"].get("serviceAccountName") != name
        or pod["spec"].get("nodeSelector")
        != {"homelab.tfdraw.dev/stateless-compute": "true"}
        or len(containers) != 1
        or containers[0].get("command") != ["node", "--import", "tsx", script]
        or {"name": batch_key, "value": "4"} not in containers[0].get("env", [])
        or not re.fullmatch(
            r"ghcr\.io/tusharsariya/gemini-studio@sha256:[0-9a-f]{64}",
            containers[0]["image"],
        )
    ):
        raise DispatcherBlocked("Invalid bounded Gemini Job template")
    demand = podset_requests({"template": pod, "count": 1})
    if any(
        demand.get(resource, 0) <= 0
        for resource in ("cpu", "memory", "ephemeral-storage")
    ):
        raise DispatcherBlocked("Job resource requests are missing")
    if not any(
        not excess(demand, available_budget(profile))
        for profile in config["potentialProfiles"].values()
    ):
        raise DispatcherBlocked("Job cannot fit a reviewed retained worker profile")
    return job


def items(kube, url):
    result = kube.request(url)
    if result.get("metadata", {}).get("continue"):
        raise DispatcherBlocked("Incomplete Kubernetes list")
    return result["items"]


def outcome(job):
    if job["metadata"].get("deletionTimestamp"):
        return "cancelled"
    conditions = job.get("status", {}).get("conditions", [])
    for terminal in ("Failed", "Complete"):
        if any(c["type"] == terminal and c["status"] == "True" for c in conditions):
            return terminal.lower()
    return "pending"


def observe_jobs(kube):
    selector = urllib.parse.urlencode({"labelSelector": PRODUCER + "=" + PRODUCER_NAME})
    jobs = items(kube, JOBS + "?" + selector)
    workloads = items(kube, WORKLOADS)
    reserved = set()
    for workload in workloads:
        status = workload.get("status", {})
        if status.get("admission") or any(
            c["type"] in ("Admitted", "QuotaReserved") and c["status"] == "True"
            for c in status.get("conditions", [])
        ):
            reserved.update(
                ref["uid"]
                for ref in workload["metadata"].get("ownerReferences", [])
                if ref.get("kind") == "Job" and ref.get("controller") is True
            )
    for job in jobs:
        meta = job["metadata"]
        role = meta["labels"].get(ROLE)
        if (
            role not in ROLES
            or meta.get("namespace") != NAMESPACE
            or meta["labels"].get(PRODUCER) != PRODUCER_NAME
            or meta["labels"].get("app") != "gemini-" + role
            or not re.fullmatch(r"gemini-" + role + r"-[0-9a-f]{16}", meta["name"])
            or not meta["uid"]
        ):
            raise DispatcherBlocked("Conflicting dispatcher Job identity")
    return jobs, reserved


def record_outcomes(state, jobs, now):
    current = {}
    observed = state["observed"]
    for job in sorted(jobs, key=lambda entry: entry["metadata"]["creationTimestamp"]):
        meta = job["metadata"]
        uid, role, result = meta["uid"], meta["labels"][ROLE], outcome(job)
        current[uid] = {"role": role, "result": result}
        if result != "pending" and observed.get(uid, {}).get("result") != result:
            record_result(state, role, result, now)
    for uid, prior in observed.items():
        if uid not in current and prior["result"] == "pending":
            record_result(state, prior["role"], "cancelled", now)
    state["observed"] = current


def record_result(state, role, result, now):
    retry = state["retry"]
    failures = min(5, retry.get(role, {}).get("failures", 0) + 1)
    if result == "complete":
        retry.pop(role, None)
    else:
        retry[role] = {
            "failures": failures,
            "until": now + min(900, 60 * 2 ** (failures - 1)),
        }


def choose_role(counts, jobs, reserved, state, limits, now):
    summary = {}
    for role in ROLES:
        role_jobs = [job for job in jobs if job["metadata"]["labels"][ROLE] == role]
        owned = [
            job
            for job in role_jobs
            if outcome(job) == "pending" or job["metadata"].get("deletionTimestamp")
        ]
        waiting = [
            j
            for j in owned
            if j["spec"].get("suspend") is True and j["metadata"]["uid"] not in reserved
        ]
        oldest_wait = max(
            (now - timestamp(j["metadata"]["creationTimestamp"]) for j in waiting),
            default=0,
        )
        longest_running = max(
            (
                now - timestamp(job["status"]["startTime"])
                for job in owned
                if job.get("status", {}).get("startTime")
            ),
            default=0,
        )
        cooldown = state["retry"].get(role, {}).get("until", 0)
        summary[role] = {
            "outstanding": len(owned),
            "waiting": len(waiting),
            "oldestWaitingSeconds": max(0, int(oldest_wait)),
            "reserved": sum(job["metadata"]["uid"] in reserved for job in owned),
            "oldestRunningSeconds": max(0, int(longest_running)),
            "cooldownSeconds": max(0, int(cooldown - now)),
            "completedJobs": sum(outcome(job) == "complete" for job in role_jobs),
            "failedJobs": sum(outcome(job) == "failed" for job in role_jobs),
            "runnable": counts[role]["runnable"],
            "activeLeases": counts[role]["active_leases"],
            "delayed": counts[role]["delayed"],
            "pendingRetries": counts[role]["pending_retries"],
            "oldestPendingSeconds": counts[role]["oldest_pending_seconds"],
        }
    if sum(row["waiting"] for row in summary.values()) >= 2:
        return None, summary
    preferred = (state["intent"] or {}).get("role")
    for role in sorted(
        ROLES, key=lambda r: (r != preferred, -counts[r]["oldest_pending_seconds"], r)
    ):
        row = summary[role]
        if (
            row["outstanding"] < limits[role]
            and row["waiting"] == 0
            and row["runnable"] > 4 * row["outstanding"]
            and now >= state["retry"].get(role, {}).get("until", 0)
        ):
            return role, summary
    return None, summary


def save_state(kube, obj, state):
    updated = copy.deepcopy(obj)
    updated.setdefault("data", {})["state"] = json.dumps(state, separators=(",", ":"))
    return kube.request(STATE, method="PUT", body=updated)


def dispatch(kube, sample, config, now):
    # Dynamic nominal quota may be zero while both workers sleep. Validate
    # the routes and reviewed potential envelopes, and let Kueue admit work.
    local, cluster = kube.request(LOCAL_QUEUE), kube.request(CLUSTER_QUEUE)
    if (
        local["spec"]["clusterQueue"] != "homelab-compute"
        or not active(local)
        or not active(cluster)
    ):
        raise DispatcherBlocked("Background admission route is inactive")
    counts = validate_sample(sample, now)
    policy, binding = kube.request(POLICY), kube.request(BINDING)
    verify_admission(policy, binding)
    native_gate = config.get("nativeAging") is True
    grant = {}
    if native_gate:
        if (
            cluster["spec"].get("cohortName") != "homelab-batch-capacity"
            or binding["spec"].get("paramRef")
            != {
                "name": "homelab-native-aging-grant",
                "namespace": NAMESPACE,
                "parameterNotFoundAction": "Deny",
            }
            or not any(
                v.get("name") == "standardRelease"
                for v in policy["spec"].get("variables", [])
            )
        ):
            raise DispatcherBlocked("Native aging gate is not ready")
        grant = kube.request(GRANT_PATH)["data"]
        if set(grant) != {"jobUID", "workloadUID", "queue"} or (
            any(grant.values())
            and (not all(grant.values()) or grant["queue"] not in LANES.values())
        ):
            raise DispatcherBlocked("Invalid native aging grant")
    templates = kube.request(CONFIG)
    if (
        templates["metadata"]["uid"] != config["templateUID"]
        or templates["metadata"]
        .get("annotations", {})
        .get("homelab.tfdraw.dev/studio-source-revision")
        != config["studioRevision"]
    ):
        raise DispatcherBlocked("Unreviewed Studio template identity")
    jobs, reserved = observe_jobs(kube)
    control = kube.request(STATE)
    if not control["metadata"]["uid"] or not control["metadata"]["resourceVersion"]:
        raise DispatcherBlocked("Dispatcher state identity is missing")
    original = json.loads(control.get("data", {}).get("state", "{}"))
    state = original or {"sequence": 0, "intent": None, "observed": {}, "retry": {}}
    state = copy.deepcopy(state)
    record_outcomes(state, jobs, now)
    if grant.get("jobUID"):
        reserved.add(grant["jobUID"])
    role, summary = choose_role(
        counts, jobs, reserved, state, config["maxOutstanding"], now
    )
    intent = state["intent"]
    if intent:
        matched = next(
            (job for job in jobs if job["metadata"]["name"] == intent["name"]), None
        )
        if matched:
            if (
                matched["metadata"]
                .get("annotations", {})
                .get("homelab.tfdraw.dev/dispatcher-origin")
                != control["metadata"]["uid"]
            ):
                raise DispatcherBlocked("Unexpected Job for persisted submission")
            state["intent"] = None
            save_state(kube, control, state)
            return {"reason": "previous_submission_observed", "roles": summary}
        if (
            now >= intent["deadline"]
            or intent.get("nativeAging", False) != native_gate
            or intent["templateHash"] != config["templateSha256"][intent["role"]]
        ):
            raise DispatcherBlocked(
                "Unconfirmed expired Job submission requires operator reconciliation"
            )
        if (
            now < max(intent["retryAt"], state.get("nextSubmissionAt", 0))
            or role != intent["role"]
            or grant.get("jobUID")
        ):
            if state != original:
                save_state(kube, control, state)
            return {"reason": "waiting_to_reconcile_submission", "roles": summary}
        intent["retryAt"] = now + 45
        role = intent["role"]
    elif (
        role is not None
        and not grant.get("jobUID")
        and now >= state.get("nextSubmissionAt", 0)
    ):
        state["sequence"] += 1
        identity = f"{control['metadata']['uid']}:{state['sequence']}"
        suffix = hashlib.sha256(identity.encode()).hexdigest()[:16]
        intent = {
            "name": f"gemini-{role}-{suffix}",
            "role": role,
            "templateHash": config["templateSha256"][role],
            "deadline": now + INTENT_DEADLINE,
            "retryAt": now + 45,
            "firstAttempt": now,
            "nativeAging": native_gate,
        }
        state["intent"] = intent
    else:
        if original and state != original:
            save_state(kube, control, state)
        aged = any(
            row["oldestWaitingSeconds"] >= MAX_WAIT_AGE for row in summary.values()
        )
        return {
            "reason": "suspended_job_requires_review" if aged else "no_eligible_demand",
            "roles": summary,
        }

    job = reviewed_template(templates, role, config)
    job["metadata"].update(name=intent["name"], namespace=NAMESPACE)
    job["metadata"]["labels"].update({PRODUCER: PRODUCER_NAME, ROLE: role})
    job["metadata"].setdefault("annotations", {})[
        "homelab.tfdraw.dev/dispatcher-origin"
    ] = control["metadata"]["uid"]
    # Update by resourceVersion before sending the create. Only the winner of
    # the CAS can submit. A replacement retries the same name after ambiguity.
    state["nextSubmissionAt"] = now + 60
    if native_gate:
        job["metadata"]["annotations"][GATE_ANNOTATION] = ADMISSION_GATE
    submitted_state = save_state(kube, control, state)
    try:
        kube.request(JOBS, method="POST", body=job)
    except APIError as error:
        if error.status == 429:
            # Throttle is an explicit API response before resource creation.
            # Keep the intent's name during the retry window.
            wait = max(60, error.retry_after)
            intent["retryAt"] = now + wait
            intent["deadline"] = min(
                intent["firstAttempt"] + 1200,
                max(intent["deadline"], now + wait + INTENT_DEADLINE),
            )
            record_result(state, role, "throttled", now)
            save_state(kube, submitted_state, state)
            return {"reason": "api_throttled", "roles": summary}
        if error.status in (400, 401, 403, 404, 422):
            state["intent"] = None
            record_result(state, role, "rejected", now)
            save_state(kube, submitted_state, state)
            return {"reason": "job_rejected", "roles": summary}
        if error.status != 409:
            raise
    return {"reason": "submitted_or_existing", "roles": summary}


def configuration(path):
    config = json.loads(path.read_text())
    if config.get("enabled") is not True:
        return None
    caps = config["maxOutstanding"]
    if set(caps) != set(ROLES) or any(
        type(cap) is not int or not 0 <= cap <= (8 if role == "compression" else 1)
        for role, cap in caps.items()
    ):
        raise DispatcherBlocked("Unreviewed role caps")
    if (
        not config["templateUID"]
        or not re.fullmatch(r"[0-9a-f]{40}", config["studioRevision"])
        or set(config["templateSha256"]) != set(ROLES)
        or not all(
            re.fullmatch(r"[0-9a-f]{64}", digest)
            for digest in config["templateSha256"].values()
        )
        or not config["potentialProfiles"]
    ):
        raise DispatcherBlocked("Missing reviewed dispatcher settings")
    return config


def main():
    try:
        config = configuration(Path("/settings/dispatcher.json"))
        if config is None:
            return
        sample = sample_backlog()
        print(
            json.dumps(
                dispatch(Kubernetes(), sample, config, time.time()),
                separators=(",", ":"),
            )
        )
    except (DispatcherBlocked, APIError) as error:
        # All messages from these typed errors are constant and credential-free.
        print(json.dumps({"reason": str(error)}))
        raise SystemExit(1) from None
    except (KeyError, OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        print('{"reason":"dispatcher_observation_failed"}')
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
