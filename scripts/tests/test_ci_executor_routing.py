"""Routine jobs route through CI_EXECUTOR, cluster maintenance through CI_OPERATOR."""
from pathlib import Path
import re
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / '.github/workflows'

# The operator runners on the owner's Mac (docs/runbooks/mac-operator-runner.md):
# Linux containers by default or the native macOS runner, both labelled
# homelab-operator, with hosted ubuntu-latest as the fallback while
# vars.CI_OPERATOR is unset. No OS label, so either form can take the job.
OPERATOR = ("vars.CI_OPERATOR == 'mac' && "
            """fromJSON('["self-hosted","homelab-operator"]') || 'ubuntu-latest'""")

# Jobs that deliberately bypass the CI_EXECUTOR switch. '*' covers every job in
# the workflow. Anything not listed here must route through vars.CI_EXECUTOR so
# that routine CI runs on ARC and ubuntu-latest remains only the unset fallback.
CIRCULAR = {
    # Operate on the always-on cluster that hosts runner admission.
    ('portal-requests', 'reconcile'),
    # Reconcile protected Studio credentials independently of worker admission.
    ('gemini-credentials', 'reconcile'),
    # Deliver Studio release Secrets independently of worker admission.
    ('gemini-release-secrets', 'deliver'),
    ('gemini-physical-storage-canary', 'canary'),
    ('gemini-physical-database-canary', 'proof'),
    ('gemini-legacy-image-smoke', 'smoke'),
    ('gemini-recovery-ledger-init', 'ledger'),
    # Fences Studio and must keep working while worker admission is affected.
    ('gemini-portable-cutover', 'cutover'),
    ('kueue-physical-headroom', 'smoke'),
    ('gemini-physical-storage-canary', 'registry'),
    # Mutate the cluster, nodes or admission path that ARC runners depend on.
    ('homelab-ci-admission', 'admission'),
    # Frees the admission apply's lock, which must work when ARC does not.
    ('homelab-ci-admission', 'unlock'),
    ('homelab-worker-maintenance', '*'),
    ('homelab-capacity-host', '*'),
    # Prove Kueue independently of the production runner admission path.
    ('kueue-contention', 'fixture'),
    # External coordinator and helpers control the hosts running ARC.
    ('retained-power-deploy', 'deploy'),
    # Initial freeze RBAC must not depend on admission by that coordinator.
    ('retained-power-deploy', 'freeze-rbac'),
    ('homelab-quota-acceptance', '*'),
    ('homelab-etcd-backup', '*'),
    # Weekly vulnerability cron must not depend on homelab/ARC nodes being awake.
    ('security-scan', '*'),
    # The expiration alert must never wake the workers.
    ('chat-certificate', 'check'),
    # Weekly/PR CodeQL SAST and OpenSSF Scorecard stay hosted (large CodeQL bundle + cron independence).
    ('codeql', '*'),
    ('scorecard', '*'),
    # Builds the control-plane power coordinator that wakes the hosts running ARC.
    ('homelab-coordinator-image', 'build'),
    # Builds the image that the ARC runners themselves run.
    ('ci-runner-image', 'build'),
    # Recovery must finish if worker admission or power fails.
    ('portal-databases', 'configure'),
    # Hosted database change with no cluster access, like portal-databases.
    ('gemini-schema', 'schema'),
    # The planner and the check of every pull request: small, and must work when ARC does not.
    ('units', 'planner'),
    ('units', 'units-gate'),
}
# Circular or bootstrap jobs that stay hosted and never use CI_OPERATOR.
HOSTED_ONLY = {
    # Private registry preflight requires neither cluster access nor the operator Mac.
    ('gemini-physical-storage-canary', 'registry'),
    # Docker-hosted kind workers must be independent of homelab admission.
    ('kueue-contention', 'fixture'),
    # Daily cron must not depend on the operator Mac being awake; age is Linux amd64.
    ('homelab-etcd-backup', '*'),
    # Weekly vulnerability cron stays hosted so it runs even when homelab nodes are asleep.
    ('security-scan', '*'),
    # The expiration alert must never wake the workers.
    ('chat-certificate', 'check'),
    # CodeQL SAST and OpenSSF Scorecard stay hosted for cron reliability and tool bundle size.
    ('codeql', '*'),
    ('scorecard', '*'),
    # Builds a linux/amd64 image with Docker, which the operator runner lacks.
    ('ci-runner-image', 'build'),
    ('homelab-coordinator-image', 'build'),
    # Recovery must finish if worker admission or power fails.
    ('portal-databases', 'configure'),
    # Hosted database change with no cluster access, like portal-databases.
    ('gemini-schema', 'schema'),
    # The planner and the check of every pull request: small, and must work when ARC does not.
    ('units', 'planner'),
    ('units', 'units-gate'),
}
# Operator jobs whose runs-on also carries a CI_EXECUTOR branch for other units.
MIXED_OPERATOR = {
    # PRs follow CI_EXECUTOR. Dispatched bootstrap always uses CI_OPERATOR.
    ('homelab-ci-admission', 'contracts'),
    # Proxmox/Talos units use the operator expression; other units follow CI_EXECUTOR.
    ('tofu-apply', 'apply'),
}
OFF_CLUSTER = {
    # Plan the Proxmox hosts and Talos control plane from outside the cluster.
    ('tofu-plan', 'proxmox-plan'),
    ('tofu-plan', 'talos-plan'),
}
HARD_WIRED_ARC = {
    # Pinned to a specific ARC scale set rather than the executor switch.
    ('homelab-arc-acceptance', '*'),
    ('postgres-backup-image', 'build'),
}
ALLOWLIST = CIRCULAR | OFF_CLUSTER | HARD_WIRED_ARC


def job_specs():
    for path in sorted(WORKFLOWS.glob('*.yml')):
        workflow = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
        for name, job in workflow.get('jobs', {}).items():
            if 'runs-on' in job:
                yield path.stem, name, str(job['runs-on']), job


def jobs():
    for workflow, name, runs_on, _ in job_specs():
        yield workflow, name, runs_on


def covered(entries, workflow, job):
    return (workflow, job) in entries or (workflow, '*') in entries


class ExecutorRouting(unittest.TestCase):
    def test_routine_jobs_use_the_executor_switch(self):
        for workflow, job, runs_on in jobs():
            with self.subTest(job=f'{workflow}/{job}'):
                if 'CI_EXECUTOR' not in runs_on:
                    self.assertTrue(covered(ALLOWLIST, workflow, job),
                                    'route through vars.CI_EXECUTOR or add a reasoned allowlist entry')

    def test_hosted_by_design_jobs_do_not_use_arc_labels(self):
        for workflow, job, runs_on in jobs():
            if 'CI_EXECUTOR' in runs_on or covered(HARD_WIRED_ARC, workflow, job):
                continue
            if covered(CIRCULAR | OFF_CLUSTER, workflow, job):
                with self.subTest(job=f'{workflow}/{job}'):
                    self.assertIsNone(re.search(r'homelab-talos', runs_on))

    def test_allowlist_has_no_stale_entries(self):
        bypassing = {(workflow, job) for workflow, job, runs_on in jobs() if 'CI_EXECUTOR' not in runs_on}
        for workflow, job in ALLOWLIST:
            with self.subTest(entry=f'{workflow}/{job}'):
                if job == '*':
                    self.assertTrue(any(w == workflow for w, _ in bypassing))
                else:
                    self.assertIn((workflow, job), bypassing)

    def test_cluster_maintenance_uses_the_operator_switch(self):
        operator_jobs = (CIRCULAR | OFF_CLUSTER) - HOSTED_ONLY
        for workflow, job, runs_on in jobs():
            if covered(operator_jobs, workflow, job):
                with self.subTest(job=f'{workflow}/{job}'):
                    self.assertEqual(runs_on, '${{ ' + OPERATOR + ' }}')
                    self.assertNotIn('CI_EXECUTOR', runs_on)
                    self.assertNotIn('homelab-talos', runs_on)
            elif covered(MIXED_OPERATOR, workflow, job):
                with self.subTest(job=f'{workflow}/{job}'):
                    self.assertIn('(' + OPERATOR + ')', runs_on)

    def test_hosted_only_jobs_never_use_the_operator(self):
        seen = set()
        for workflow, job, runs_on in jobs():
            for entry in HOSTED_ONLY:
                if covered({entry}, workflow, job):
                    seen.add(entry)
                    with self.subTest(job=f'{workflow}/{job}'):
                        self.assertNotIn('CI_OPERATOR', runs_on)
                        self.assertNotIn('homelab-operator', runs_on)
        self.assertEqual(seen, HOSTED_ONLY, 'stale HOSTED_ONLY entry')

    def test_runner_units_are_never_applied_from_the_runners_they_manage(self):
        runs_on = next(value for workflow, job, value in jobs() if (workflow, job) == ('tofu-apply', 'apply'))
        off_cluster = runs_on.split('(' + OPERATOR + ')')[0]
        for unit in ('kubernetes-homelab-management', 'kubernetes-homelab-ci'):
            self.assertIn("contains(fromJSON(needs.detect.outputs.units).*.id, '" + unit + "')", off_cluster)

    def test_operator_jobs_require_the_prod_environment(self):
        # prod holds the operator secrets and OIDC trust; it is unrestricted because PR
        # plans and apply-before-merge deploy from refs/pull/N/merge. See
        # docs/runbooks/mac-operator-runner.md for the main-only hardening path.
        operator_jobs = [(workflow, name, job) for workflow, name, runs_on, job in job_specs()
                         if 'CI_OPERATOR' in runs_on or 'homelab-operator' in runs_on]
        self.assertTrue(operator_jobs)
        for workflow, name, job in operator_jobs:
            with self.subTest(job=f'{workflow}/{name}'):
                environment = job.get('environment')
                if isinstance(environment, dict):
                    environment = environment.get('name')
                self.assertEqual(environment, 'prod')


    def test_canary_registry_uses_only_the_protected_read_pair(self):
        jobs = {
            name: job for workflow, name, _, job in job_specs()
            if workflow == 'gemini-physical-storage-canary'
        }
        self.assertEqual(
            jobs['registry']['permissions'], {'contents': 'read'}
        )
        self.assertEqual(
            jobs['canary']['permissions'],
            {'contents': 'read', 'id-token': 'write'}
        )
        for step in jobs['canary']['steps']:
            self.assertTrue({'GHCR_READ_USER', 'GHCR_READ_TOKEN'}.isdisjoint(step.get('env', {})))
        registry_steps = jobs['registry']['steps']
        self.assertEqual(len(registry_steps), 2)
        self.assertTrue(registry_steps[1]['run'].endswith(' registry'))
        self.assertEqual(
            set(registry_steps[1]['env']),
            {'GHCR_READ_USER', 'GHCR_READ_TOKEN'},
        )


if __name__ == '__main__':
    unittest.main()
