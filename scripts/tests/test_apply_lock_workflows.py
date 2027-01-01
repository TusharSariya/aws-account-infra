"""Every workflow in the tofu-apply queue takes the apply lock, or says why not."""
from pathlib import Path
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / '.github/workflows'
ACTION = './.github/actions/apply-lock'
APPLY_ROLE = '${{ vars.TOFU_APPLY_ROLE_ARN }}'
ALWAYS = "always() && steps.lock.outcome != 'skipped'"

# In the queue, but they do not take the lock. A new entry needs a reason that holds
# while another pull request has half-applied changes.
EXEMPT = {
    'gemini-legacy-image-smoke': 'A temporary, isolated test that leaves nothing behind',
    'gemini-physical-database-canary': 'A temporary read-only proof that changes no data or state',
    'gemini-physical-storage-canary': 'A temporary canary that leaves nothing behind',
    'kueue-physical-headroom': 'A disposable measurement that leaves nothing behind',
}
# Takes it in the name of the pull request instead. test_apply_lock.py checks how.
BY_PULL_REQUEST = {'tofu-apply'}

# job: (when it takes the lock, the state it records, the first step that changes something)
LOCKED = {
    'gemini-storage-rollout': {'rollout': (
        "inputs.mode == 'apply' || inputs.mode == 'refresh-apply'", 'aws-staging-homelab-recovery',
        'Review or apply the recovery plan')},
    'homelab-ci-admission': {'admission': (
        "github.event_name == 'workflow_dispatch' && inputs.mode == 'apply'",
        "kubernetes-homelab-${{ matrix.scope == 'cache' && 'ci' || 'management' }}",
        'Hold application capacity during infrastructure work')},
    'retained-power-deploy': {
        'freeze-rbac': (None, None, 'Reconcile freeze permission'),
        'deploy': (None, None, 'Wake and freeze both hosts')},
    'homelab-worker-maintenance': {'worker-reboot': (
        "github.event_name != 'pull_request'", None, './.github/actions/talos-check')},
    'homelab-quota-acceptance': {'proof': (
        None, None, 'Prepare bounded fixtures and prove application isolation')},
    'homelab-capacity-host': {'reconcile': (
        None, None, 'Reconcile host from reviewed source and independent credentials')},
    'gemini-portable-cutover': {'cutover': (
        "inputs.operation != 'preflight' && inputs.operation != 'status'", None,
        'Run one cutover operation')},
    'portal-requests': {'reconcile': (
        "inputs.operation != 'plan'", None, 'Reconcile approved memory requests only')},
    'gemini-credentials': {'reconcile': (
        "inputs.operation != 'plan'", None, 'Deliver the selected Studio runtime credential')},
    'gemini-release-secrets': {'deliver': (
        "inputs.operation != 'plan'", None, 'Deliver the selected release object')},
    'gemini-recovery-ledger-init': {'ledger': (
        "inputs.operation != 'plan'", None, 'Review or initialize the first finite ledger')},
}


def load(path):
    return yaml.load(path.read_text(), Loader=yaml.BaseLoader)


def queued(workflow):
    holders = [workflow, *workflow.get('jobs', {}).values()]
    return any('tofu-apply' in str(holder.get('concurrency', '')) for holder in holders)


def lock_steps(job, command):
    return [(index, step) for index, step in enumerate(job['steps'])
            if step.get('uses') == ACTION and step['with']['command'] == command]


class ApplyLockWorkflows(unittest.TestCase):
    def test_every_queued_workflow_takes_the_lock_or_is_exempt(self):
        found = {path.stem for path in WORKFLOWS.glob('*.y*ml') if queued(load(path))}
        self.assertEqual(found, set(LOCKED) | set(EXEMPT) | BY_PULL_REQUEST,
                         'take the apply lock or add a reasoned exemption')
        self.assertFalse(set(LOCKED) & set(EXEMPT))

    def test_only_listed_jobs_use_the_lock_action(self):
        users = {(path.stem, name) for path in WORKFLOWS.glob('*.y*ml')
                 for name, job in load(path)['jobs'].items()
                 if any(step.get('uses') == ACTION for step in job.get('steps', []))}
        listed = {(workflow, job) for workflow, jobs in LOCKED.items() for job in jobs}
        self.assertEqual(users, listed | {('homelab-ci-admission', 'unlock')})

    def test_taken_before_the_first_change_with_the_apply_role(self):
        for workflow, jobs in LOCKED.items():
            document = load(WORKFLOWS / f'{workflow}.yml')
            for name, (condition, state, change) in jobs.items():
                with self.subTest(job=f'{workflow}/{name}'):
                    job = document['jobs'][name]
                    [(index, take)] = lock_steps(job, 'take')
                    self.assertEqual(take['id'], 'lock')
                    self.assertEqual(take.get('if'), condition)
                    self.assertEqual(take['with']['role-arn'], APPLY_ROLE)
                    self.assertEqual(take['with'].get('state'), state)
                    self.assertEqual(
                        [step.get('name', step.get('uses')) for step in job['steps']][index + 1], change)
                    self.assertNotIn('continue-on-error', take)
                    self.assertEqual(job['environment'], 'prod')
                    permissions = job['permissions']
                    self.assertEqual(permissions['id-token'], 'write')
                    # Without these a finished holder could not be recognised.
                    # The admission job also lists a pull request's plan on it.
                    pulls = 'write' if workflow == 'homelab-ci-admission' else 'read'
                    self.assertEqual((permissions['actions'], permissions['pull-requests']), ('read', pulls))

    def test_freed_when_the_run_ends(self):
        for workflow, jobs in LOCKED.items():
            document = load(WORKFLOWS / f'{workflow}.yml')
            # The last job to change anything frees it.
            if workflow == 'homelab-ci-admission':
                unlock = document['jobs']['unlock']
                self.assertEqual(unlock['needs'], 'admission')
                self.assertTrue(unlock['if'].startswith('always() && '))
                self.assertIn(jobs['admission'][0], unlock['if'])
                last, condition = unlock, 'always()'
            else:
                last, condition = document['jobs'][list(jobs)[-1]], ALWAYS
            with self.subTest(workflow=workflow):
                [(index, free)] = lock_steps(last, 'free')
                self.assertEqual(index, len(last['steps']) - 1)
                self.assertEqual(free['if'], condition)
                self.assertEqual(free['with']['role-arn'], APPLY_ROLE)
        retained = load(WORKFLOWS / 'retained-power-deploy.yml')['jobs']
        [(_, free)] = lock_steps(retained['freeze-rbac'], 'free')
        self.assertEqual(free['if'], "(failure() || cancelled()) && steps.lock.outcome != 'skipped'")
        self.assertEqual(retained['deploy']['needs'], 'freeze-rbac')

    def test_freeze_rbac_runs_only_by_hand_from_main(self):
        jobs = load(WORKFLOWS / 'retained-power-deploy.yml')['jobs']
        dispatched = "github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'"
        self.assertEqual(jobs['freeze-rbac']['if'], dispatched)
        self.assertEqual(jobs['deploy']['if'], dispatched)
        # The tests still run on pull requests, so they cannot wait for a skipped job.
        self.assertNotIn('needs', jobs['contracts'])

    def test_worker_maintenance_is_called_only_by_the_lock_holder(self):
        callers = {path.stem for path in WORKFLOWS.glob('*.y*ml')
                   for job in load(path)['jobs'].values()
                   if job.get('uses', '').endswith('/homelab-worker-maintenance.yml')}
        self.assertEqual(callers, {'tofu-apply'})
        self.assertEqual(set(load(WORKFLOWS / 'tofu-apply.yml')['on']), {'pull_request'})

    def test_storage_refresh_apply_uses_the_apply_role(self):
        job = load(WORKFLOWS / 'gemini-storage-rollout.yml')['jobs']['rollout']
        role = next(step['with']['role-to-assume'] for step in job['steps']
                    if 'role-to-assume' in step.get('with', {}))
        self.assertEqual(role, "${{ (inputs.mode == 'apply' || inputs.mode == 'refresh-apply') && "
                               "vars.TOFU_APPLY_ROLE_ARN || vars.TOFU_PLAN_ROLE_ARN }}")

    def test_the_action_keeps_its_credentials_to_itself(self):
        action = (ROOT / '.github/actions/apply-lock/action.yml').read_text()
        self.assertNotIn('GITHUB_ENV', action)
        self.assertNotIn('force-release', action)
        self.assertIn('"dynamodb:LeadingKeys":"pipeline/apply"', action)


if __name__ == '__main__':
    unittest.main()
