import copy
import hashlib
import json
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from homelab_capacity import gemini_dispatch as d


def when(now):
    return datetime.fromtimestamp(now, UTC).isoformat()


def backlog(now, compression=0, sync=0):
    return [
        dict(
            role=role,
            sampled_at=when(now),
            runnable=count,
            active_leases=0,
            delayed=0,
            pending_retries=0,
            oldest_pending_seconds=100 if role == "compression" else 50,
        )
        for role, count in (("compression", compression), ("sync", sync))
    ]


def template(role):
    script, batch_key = (
        ("cluster/worker.ts", "STUDIO_CODEC_BATCH_MAX")
        if role == "compression"
        else ("cluster/sync-worker.ts", "STUDIO_SYNC_BATCH_MAX")
    )
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "labels": {
                "app": "gemini-" + role,
                "kueue.x-k8s.io/queue-name": "homelab-background",
                "kueue.x-k8s.io/priority-class": "homelab-compute",
            },
        },
        "spec": {
            "suspend": True,
            "backoffLimit": 0,
            "parallelism": 1,
            "completions": 1,
            "activeDeadlineSeconds": 600,
            "ttlSecondsAfterFinished": 900,
            "template": {
                "spec": {
                    "automountServiceAccountToken": False,
                    "restartPolicy": "Never",
                    "serviceAccountName": "gemini-" + role,
                    "nodeSelector": {"homelab.tfdraw.dev/stateless-compute": "true"},
                    "containers": [
                        {
                            "name": role,
                            "command": ["node", "--import", "tsx", script],
                            "env": [{"name": batch_key, "value": "4"}],
                            "image": "ghcr.io/tusharsariya/gemini-studio@sha256:"
                            + "1" * 64,
                            "resources": {
                                "requests": {
                                    "cpu": "1",
                                    "memory": "128Mi",
                                    "ephemeral-storage": "256Mi",
                                }
                            },
                        }
                    ],
                },
            },
        },
    }


class FixtureKube:
    def __init__(self):
        templates = {role + ".json": json.dumps(template(role)) for role in d.ROLES}
        self.settings = {
            "templateUID": "reviewed-templates",
            "studioRevision": "a" * 40,
            "templateSha256": {
                role: hashlib.sha256(templates[role + ".json"].encode()).hexdigest()
                for role in d.ROLES
            },
            "maxOutstanding": {"compression": 2, "sync": 1},
            "potentialProfiles": {
                "talos-worker-01": {
                    "cpu": "2",
                    "memory": "1Gi",
                    "ephemeral-storage": "1Gi",
                    "pods": "1",
                },
            },
        }
        queue_status = {"conditions": [{"type": "Active", "status": "True"}]}
        self.objects = {
            d.STATE: {"metadata": {"uid": "journal", "resourceVersion": "1"}},
            d.CONFIG: {
                "data": templates,
                "metadata": {
                    "uid": "reviewed-templates",
                    "annotations": {
                        "homelab.tfdraw.dev/studio-source-revision": "a" * 40,
                    },
                },
            },
            d.LOCAL_QUEUE: {
                "spec": {"clusterQueue": "homelab-compute"},
                "status": queue_status,
            },
            d.CLUSTER_QUEUE: {"spec": {"resourceGroups": []}, "status": queue_status},
            d.WORKLOADS: {"items": []},
            d.POLICY: {
                "spec": {
                    "failurePolicy": "Fail",
                    "matchConstraints": {
                        "namespaceSelector": {
                            "matchExpressions": [
                                {
                                    "key": "kubernetes.io/metadata.name",
                                    "operator": "In",
                                    "values": [d.NAMESPACE],
                                },
                            ]
                        },
                        "resourceRules": [
                            {
                                "apiGroups": ["batch"],
                                "apiVersions": ["v1"],
                                "resources": ["jobs"],
                                "operations": ["CREATE"],
                            },
                        ],
                    },
                }
            },
            d.BINDING: {
                "spec": {
                    "policyName": "homelab-gemini-job-admission",
                    "validationActions": ["Deny"],
                }
            },
        }
        self.jobs = []
        self.creates = []
        self.updates = 0
        self.now = 1000
        self.lose_ack = False
        self.drop_create = False
        self.reject = False
        self.throttle = False
        self.cas_conflict = False

    def request(self, path, method="GET", body=None):
        if method == "PUT" and path == d.STATE:
            version = self.objects[d.STATE]["metadata"]["resourceVersion"]
            if self.cas_conflict or body["metadata"]["resourceVersion"] != version:
                raise d.APIError(409)
            self.updates += 1
            self.objects[path] = copy.deepcopy(body)
            self.objects[path]["metadata"]["resourceVersion"] = str(int(version) + 1)
            return self.objects[path]
        if method == "POST" and path == d.JOBS:
            self.creates.append(copy.deepcopy(body))
            if self.drop_create:
                raise TimeoutError()
            if self.reject:
                raise d.APIError(403)
            if self.throttle:
                raise d.APIError(429, retry_after=120)
            if any(
                job["metadata"]["name"] == body["metadata"]["name"] for job in self.jobs
            ):
                raise d.APIError(409)
            job = copy.deepcopy(body)
            job["metadata"].update(
                uid=f"job-{len(self.creates)}", creationTimestamp=when(self.now)
            )
            self.jobs.append(job)
            if self.lose_ack:
                raise TimeoutError()
            return job
        assert method == "GET"
        return copy.deepcopy(
            {"items": self.jobs}
            if path.startswith(d.JOBS + "?")
            else self.objects[path]
        )

    def tick(self, compression=0, sync=0, advance=0):
        self.now += advance
        return d.dispatch(
            self, backlog(self.now, compression, sync), self.settings, self.now
        )


def test_no_backlog_or_stale_metrics_create_no_demand():
    fixture = FixtureKube()
    assert fixture.tick()["reason"] == "no_eligible_demand"
    assert fixture.updates == 0
    with pytest.raises(d.DispatcherBlocked, match="Stale backlog"):
        d.dispatch(
            fixture, backlog(fixture.now - 31, 100), fixture.settings, fixture.now
        )
    assert not fixture.creates


def test_lost_ack_and_restart_observe_one_suspended_job():
    kube = FixtureKube()
    kube.lose_ack = True
    with pytest.raises(TimeoutError):
        kube.tick(compression=100)
    kube.lose_ack = False
    assert (
        kube.tick(compression=100, advance=60)["reason"]
        == "previous_submission_observed"
    )
    summary = kube.tick(compression=100, advance=60)
    assert summary["roles"]["compression"]["waiting"] == 1
    assert len(kube.creates) == 1
    assert kube.creates[0]["spec"]["suspend"] is True
    assert (
        kube.creates[0]["metadata"]["labels"]["kueue.x-k8s.io/priority-class"]
        == "homelab-compute"
    )


def test_expired_ambiguous_submission_does_not_generate_second_identity():
    kube = FixtureKube()
    kube.drop_create = True
    with pytest.raises(TimeoutError):
        kube.tick(sync=100)
    with pytest.raises(TimeoutError):
        kube.tick(sync=100, advance=60)
    with pytest.raises(d.DispatcherBlocked, match="Unconfirmed expired"):
        kube.tick(sync=100, advance=120)
    assert len({j["metadata"]["name"] for j in kube.creates}) == 1


def test_caps_charge_reservation_and_wait_for_review_instead_of_deleting():
    kube = FixtureKube()
    kube.tick(compression=100)
    kube.tick(compression=100, advance=60)
    kube.objects[d.WORKLOADS]["items"] = [
        {
            "metadata": {
                "ownerReferences": [{"kind": "Job", "controller": True, "uid": "job-1"}]
            },
            "status": {"admission": {"clusterQueue": "homelab-compute"}},
        }
    ]
    kube.tick(compression=100, advance=60)
    kube.tick(compression=100, advance=60)
    result = kube.tick(compression=100, advance=301)
    assert result["reason"] == "suspended_job_requires_review"
    assert result["roles"]["compression"]["outstanding"] == 2
    assert result["roles"]["compression"]["waiting"] == 1
    assert len(kube.creates) == 2


def test_definitive_denial_clears_intent_and_backs_off():
    kube = FixtureKube()
    kube.reject = True
    assert kube.tick(sync=50)["reason"] == "job_rejected"
    assert kube.tick(sync=50, advance=59)["reason"] == "no_eligible_demand"
    kube.reject = False
    assert kube.tick(sync=50, advance=1)["reason"] == "submitted_or_existing"
    assert len(kube.creates) == 2


def test_cancellation_backs_off_without_deleting_job():
    kube = FixtureKube()
    kube.tick(sync=25)
    kube.tick(sync=25, advance=60)
    kube.jobs[0]["metadata"]["deletionTimestamp"] = when(kube.now)
    assert kube.tick(sync=25, advance=1)["reason"] == "no_eligible_demand"
    kube.jobs.clear()
    assert kube.tick(sync=25, advance=50)["reason"] == "no_eligible_demand"
    assert kube.tick(sync=25, advance=11)["reason"] == "submitted_or_existing"
    assert len(kube.creates) == 2


@pytest.mark.parametrize(
    "change, reason",
    (
        (
            lambda k: k.settings.update(potentialProfiles={"w": {"cpu": "10m"}}),
            "cannot fit",
        ),
        (
            lambda k: k.objects[d.LOCAL_QUEUE]["spec"].update(stopPolicy="Hold"),
            "route is inactive",
        ),
        (
            lambda k: k.objects[d.BINDING]["spec"].update(validationActions=["Warn"]),
            "admission guard",
        ),
        (
            lambda k: k.objects[d.CONFIG]["metadata"].update(uid="changed"),
            "Unreviewed Studio",
        ),
        (
            lambda k: k.objects[d.CONFIG]["data"].update({"compression.json": "{}"}),
            "differs from reviewed",
        ),
    ),
)
def test_unreviewed_or_impossible_demand_does_not_submit(change, reason):
    kube = FixtureKube()
    change(kube)
    with pytest.raises(d.DispatcherBlocked, match=reason):
        kube.tick(compression=100)
    assert not kube.creates


def test_state_compare_and_swap_loser_does_not_create():
    kube = FixtureKube()
    kube.cas_conflict = True
    with pytest.raises(d.APIError) as rejected:
        kube.tick(compression=100)
    assert rejected.value.status == 409
    assert not kube.creates


def test_observer_passes_tls_settings_and_credentials_outside_command(tmp_path):
    (tmp_path / "url").write_text(
        "postgresql://gemini_sandbox_backlog.ref:secret%20text@host.pooler.supabase.com:5432/postgres"
    )

    def run(command, **options):
        assert not any("secret" in argument for argument in command)
        assert options["env"]["PGSSLMODE"] == "verify-full"
        assert options["env"]["PGPASSWORD"] == "secret text"
        assert options["env"]["PGSSLROOTCERT"] == str(tmp_path / "ca.crt")
        return subprocess.CompletedProcess(command, 0, stdout="[]")

    assert d.sample_backlog(tmp_path, run=run) == []


@pytest.mark.skipif(
    not shutil.which("helm"), reason="Helm is required to render the dispatcher chart"
)
def test_chart_is_off_by_default_and_has_no_job_cleanup_permissions():
    yaml = pytest.importorskip("yaml")
    root = Path(__file__).resolve().parents[3]
    command = ["helm", "template", "always-on", str(root / "charts/homelab-always-on")]

    def owned(extra=()):
        documents = yaml.safe_load_all(
            subprocess.check_output([*command, *extra], text=True)
        )
        return [
            item
            for item in documents
            if item and item["metadata"]["name"].startswith("gemini-dispatcher")
        ]

    assert owned() == []
    config = FixtureKube().settings | {
        "enabled": True,
        "image": "ghcr.io/example/coordinator@sha256:" + "1" * 64,
    }
    documents = owned(("--set-json", "geminiDispatcher=" + json.dumps(config)))
    (cron,) = [obj for obj in documents if obj["kind"] == "CronJob"]
    assert cron["spec"]["concurrencyPolicy"] == "Forbid"
    job = cron["spec"]["jobTemplate"]["spec"]
    assert job["activeDeadlineSeconds"] == 45
    pod = job["template"]["spec"]
    assert pod["serviceAccountName"] == "gemini-dispatcher"
    assert pod["nodeSelector"] == {"node-role.kubernetes.io/control-plane": ""}
    assert all(
        "delete" not in rule["verbs"]
        for obj in documents
        for rule in obj.get("rules", [])
    )


def test_throttle_honors_retry_after_and_reuses_intent():
    kube = FixtureKube()
    kube.throttle = True
    assert kube.tick(sync=100)["reason"] == "api_throttled"
    first_name = kube.creates[0]["metadata"]["name"]
    assert (
        kube.tick(sync=100, advance=60)["reason"] == "waiting_to_reconcile_submission"
    )
    kube.throttle = False
    assert kube.tick(sync=100, advance=60)["reason"] == "submitted_or_existing"
    assert [job["metadata"]["name"] for job in kube.creates] == [first_name, first_name]


def test_duplicate_cron_pass_cannot_submit_another_role_in_same_window():
    kube = FixtureKube()
    assert kube.tick(compression=100, sync=100)["reason"] == "submitted_or_existing"
    assert (
        kube.tick(compression=100, sync=100)["reason"] == "previous_submission_observed"
    )
    assert kube.tick(compression=100, sync=100)["reason"] == "no_eligible_demand"
    assert len(kube.creates) == 1
    assert (
        kube.tick(compression=100, sync=100, advance=60)["reason"]
        == "submitted_or_existing"
    )
    assert len(kube.creates) == 2


def test_native_gate_requires_cohort_policy_and_does_not_submit_during_grant():
    kube = FixtureKube()
    kube.settings["nativeAging"] = True
    with pytest.raises(d.DispatcherBlocked, match="Native aging gate is not ready"):
        kube.tick(compression=100)
    kube.objects[d.CLUSTER_QUEUE]["spec"]["cohortName"] = "homelab-batch-capacity"
    kube.objects[d.BINDING]["spec"]["paramRef"] = {
        "name": "homelab-native-aging-grant",
        "namespace": d.NAMESPACE,
        "parameterNotFoundAction": "Deny",
    }
    kube.objects[d.POLICY]["spec"]["variables"] = [{"name": "standardRelease"}]
    kube.objects[d.GRANT_PATH] = {
        "data": {
            "jobUID": "job",
            "workloadUID": "work",
            "queue": "homelab-aging-secondary",
        }
    }
    assert kube.tick(compression=100)["reason"] == "no_eligible_demand"
    assert kube.creates == []
    kube.objects[d.GRANT_PATH]["data"] = dict.fromkeys(
        ("jobUID", "workloadUID", "queue"), ""
    )
    assert kube.tick(compression=100)["reason"] == "submitted_or_existing"
    assert (
        kube.creates[0]["metadata"]["annotations"][d.GATE_ANNOTATION]
        == d.ADMISSION_GATE
    )


def test_existing_intent_does_not_change_gate_after_uncertain_create():
    kube = FixtureKube()
    kube.drop_create = True
    with pytest.raises(TimeoutError):
        kube.tick(compression=100)
    kube.settings["nativeAging"] = True
    kube.objects[d.CLUSTER_QUEUE]["spec"]["cohortName"] = "homelab-batch-capacity"
    kube.objects[d.BINDING]["spec"]["paramRef"] = {
        "name": "homelab-native-aging-grant",
        "namespace": d.NAMESPACE,
        "parameterNotFoundAction": "Deny",
    }
    kube.objects[d.POLICY]["spec"]["variables"] = [{"name": "standardRelease"}]
    kube.objects[d.GRANT_PATH] = {
        "data": dict.fromkeys(("jobUID", "workloadUID", "queue"), "")
    }
    with pytest.raises(d.DispatcherBlocked, match="Unconfirmed expired"):
        kube.tick(compression=100, advance=60)
    assert len(kube.creates) == 1
