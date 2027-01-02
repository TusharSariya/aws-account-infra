"""Affected acceptance selection and fail-closed release gates."""
import copy
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location('units', Path(__file__).resolve().parents[1] / 'deploy-units.py')
units = importlib.util.module_from_spec(spec)
spec.loader.exec_module(units)
spec = importlib.util.spec_from_file_location('approval', Path(__file__).resolve().parents[1] / 'apply_approval.py')
approval = importlib.util.module_from_spec(spec)
spec.loader.exec_module(approval)


class SelectionTests(unittest.TestCase):
    def test_ci_plumbing_does_not_select_every_state(self):
        for path in ['.github/workflows/tofu-plan.yml', '.github/workflows/tofu-apply.yml',
                     'scripts/deploy-units.py', 'scripts/infra.sh', 'deploy-units.json']:
            self.assertEqual(units.select_units([path], units.load_units()), [], path)

    def test_every_workflow_and_runner_setup_select_no_infrastructure(self):
        root = Path(__file__).resolve().parents[2]
        paths = [str(p.relative_to(root)) for p in (root / '.github/workflows').glob('*.yml')]
        paths.extend(['.github/actions/talos-runner-setup/action.yml',
                      '.github/actions/setup-opentofu/action.yml'])
        for path in paths:
            self.assertEqual(units.select_units([path], units.load_units()), [], path)

    def test_workflow_routing_and_stages_use_selected_ids_not_dependency_metadata(self):
        selected = units.select_units(['config/environments/kubernetes/homelab/postgres-values.yaml'],
                                      units.load_units())
        self.assertEqual([u['id'] for u in selected], ['kubernetes-homelab'])
        self.assertIn('kubernetes-homelab-management', selected[0]['dependencies'])
        # A serialized-object substring check also matches dependency/watch fields.
        # Every workflow membership check must project only actual selected IDs.
        root = Path(__file__).resolve().parents[2]
        for name in ('tofu-plan.yml', 'tofu-apply.yml'):
            workflow = (root / '.github/workflows' / name).read_text()
            self.assertNotIn('contains(needs.detect.outputs.units,', workflow, name)
            for unit in ('proxmox-homelab', 'talos-homelab', 'kubernetes-homelab'):
                self.assertIn("contains(fromJSON(needs.detect.outputs.units).*.id, '" + unit + "')",
                              workflow, name)

    def test_calendar_ci_contract_does_not_deploy_the_calendar(self):
        # Code is released by lambda-package.yml. Only the release line deploys it.
        base = 'apps/lambda/python/3.14/iracing-calendar/'
        for source in ('iracing_calendar/cli.py', 'pyproject.toml', 'uv.lock', 'tests/test_auth_infrastructure.py'):
            self.assertEqual(units.select_units([base + source], units.load_units()), [], source)
        self.assertEqual(units.select_units(['scripts/iracing-package.py'], units.load_units()), [])
        selected = units.select_units(['config/environments/aws/staging/iracing-calendar.tfvars'], units.load_units())
        self.assertEqual([u['id'] for u in selected], ['aws-staging-iracing-calendar'])

    def test_shared_module_selects_only_consumers(self):
        selected = units.select_units(['modules/aws/ecr_repository/main.tf'], units.load_units())
        self.assertEqual({u['id'] for u in selected}, {'aws-staging-court-booker'})
        selected = units.select_units(['modules/aws/encrypted_s3_bucket/main.tf'], units.load_units())
        self.assertEqual({u['id'] for u in selected}, {'aws-staging-homelab-recovery'})

    def test_root_change_does_not_select_unchanged_prerequisites(self):
        selected = units.select_units(['config/environments/aws/staging/court-booker-api.tfvars'],
                                      units.ordered(units.load_units()))
        self.assertEqual([u['id'] for u in selected], ['aws-staging-court-booker-api'])

    def test_test_only_changes_do_not_require_apply_but_select_acceptance(self):
        for path, suite in [('scripts/homelab-cilium-validate.sh', 'network'),
                            ('scripts/homelab-storage-validate.py', 'pvc')]:
            with self.subTest(path=path):
                selected = units.select_units([path], units.load_units())
                self.assertEqual(selected, [])
                self.assertEqual(units.acceptance_suite([path], selected), suite)

    def test_shared_helpers_and_workflows_select_both_suites(self):
        for path in ['scripts/homelab-readiness.sh', 'scripts/talos-ci.py',
                     '.github/actions/talos-check/action.yml',
                     '.github/workflows/homelab-acceptance.yml', 'live/proxmox/homelab/main.tf']:
            with self.subTest(path=path):
                selected = units.select_units([path], units.load_units())
                self.assertEqual(units.acceptance_suite([path], selected), 'all')

    def test_unrelated_docs_and_aws_changes_do_not_run_cluster_tests(self):
        for path in ['docs/plans/homelab-recovery.md', 'apps/lambda/python/3.14/court-booker/app.py']:
            selected = units.select_units([path], units.load_units())
            self.assertEqual(units.acceptance_suite([path], selected), 'none')


class ApplicationSelectionTests(unittest.TestCase):
    def test_application_edit_selects_only_application_root(self):
        for path in ['live/kubernetes/homelab/main.tf', 'config/environments/kubernetes/homelab/pihole-values.yaml', '.github/actions/kubernetes-deploy/action.yml']:
            self.assertEqual([u['id'] for u in units.select_units([path], units.ordered(units.load_units()))], ['kubernetes-homelab'])

    def test_runner_units_are_planned_and_applied_by_ci(self):
        ordered = units.ordered(units.load_units())
        selected = units.select_units(['config/environments/kubernetes/homelab-ci/pool-values.yaml'], ordered)
        self.assertEqual([u['id'] for u in selected], ['kubernetes-homelab-management', 'kubernetes-homelab-ci'])
        # The apply job checks its stages against this order.
        tail = [u['id'] for u in ordered if u['cloud'] in ('talos', 'kubernetes')]
        workflow = (Path(__file__).resolve().parents[2] / '.github/workflows/tofu-apply.yml').read_text()
        self.assertIn('order = (' + ', '.join(repr(name) for name in tail) + ')', workflow)

    def test_order_places_applications_after_foundation(self):
        ordered = [u['id'] for u in units.ordered(units.load_units())]
        self.assertLess(ordered.index('talos-homelab'), ordered.index('kubernetes-homelab'))


class GateTests(unittest.TestCase):
    def setUp(self):
        self.needs = {'detect': {'result': 'success', 'outputs': {
            'units': '[{"id":"talos-homelab"}]', 'suite': 'all'}},
            'apply': {'result': 'success', 'outputs': {'needs_worker_reboot': 'false'}},
            'acceptance': {'result': 'success'}, 'worker-maintenance': {'result': 'skipped'}}

    def test_application_apply_cannot_be_skipped(self):
        self.needs['detect']['outputs'] = {'units': '[{"id":"kubernetes-homelab"}]', 'suite': 'none'}
        self.needs['apply']['result'] = 'skipped'
        with self.assertRaises(ValueError):
            units.acceptance_gate(self.needs, True, False)

    def test_successful_apply_and_acceptance_pass(self):
        units.acceptance_gate(self.needs, True, False)

    def test_infrastructure_pr_without_apply_label_cannot_merge(self):
        self.needs['apply']['result'] = 'skipped'
        with self.assertRaisesRegex(ValueError, 'require the apply label'):
            units.acceptance_gate(self.needs, False, False)

    def test_failed_cancelled_or_skipped_acceptance_blocks_release(self):
        for state in ['failure', 'cancelled', 'skipped']:
            needs = copy.deepcopy(self.needs)
            needs['acceptance']['result'] = state
            with self.subTest(state=state), self.assertRaises(ValueError):
                units.acceptance_gate(needs, True, False)

    def test_failed_requested_apply_cannot_hide_behind_skipped_jobs(self):
        for state in ['failure', 'cancelled', 'skipped']:
            needs = copy.deepcopy(self.needs)
            needs['apply']['result'] = state
            needs['acceptance']['result'] = 'skipped'
            with self.subTest(state=state), self.assertRaises(ValueError):
                units.acceptance_gate(needs, True, False)

    def test_test_only_pr_requires_acceptance_even_with_no_units(self):
        self.needs['detect']['outputs']['units'] = '[]'
        self.needs['apply']['result'] = 'skipped'
        units.acceptance_gate(self.needs, False, False)
        self.needs['acceptance']['result'] = 'skipped'
        with self.assertRaises(ValueError):
            units.acceptance_gate(self.needs, False, False)

    def test_unrelated_change_can_skip_apply_and_acceptance(self):
        self.needs['detect']['outputs'] = {'units': '[]', 'suite': 'none'}
        self.needs['apply']['result'] = 'skipped'
        self.needs['acceptance']['result'] = 'skipped'
        units.acceptance_gate(self.needs, False, False)

    def test_first_provision_and_requested_reboot_require_success(self):
        for first, requested in [('true', False), ('false', True)]:
            self.needs['apply']['outputs']['needs_worker_reboot'] = first
            self.needs['worker-maintenance']['result'] = 'skipped'
            with self.assertRaises(ValueError):
                units.acceptance_gate(self.needs, True, requested)
            self.needs['worker-maintenance']['result'] = 'success'
            units.acceptance_gate(self.needs, True, requested)


class ApprovalTests(unittest.TestCase):
    """One `apply` label approves one commit."""

    HEAD, OLD, MAIN = 'a' * 40, 'b' * 40, 'c' * 40

    def setUp(self):
        self.event = {'action': 'labeled', 'label': {'name': 'apply'},
                      'pull_request': {'head': {'sha': self.HEAD}}}
        self.live = {'state': 'open', 'head': {'sha': self.HEAD}, 'labels': [{'name': 'apply'}]}

    def check(self, merged_onto=None):
        approval.check(self.event, self.live, merged_onto or self.MAIN, self.MAIN)

    def test_current_approval_passes(self):
        self.check()

    def test_push_or_other_label_cannot_start_an_apply(self):
        for event in ({'action': 'synchronize'}, {'action': 'labeled', 'label': {'name': 'type:bug'}}):
            self.event = {**self.event, **event}
            with self.subTest(event=event), self.assertRaisesRegex(ValueError, 'Only adding'):
                self.check()

    def test_new_commit_removed_label_closed_or_moved_main_stops(self):
        for change, message in (({'head': {'sha': self.OLD}}, 'new commits'), ({'labels': []}, 'removed'),
                                ({'state': 'closed'}, 'no longer open')):
            live, self.live = self.live, {**self.live, **change}
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                self.check()
            self.live = live
        with self.assertRaisesRegex(ValueError, 'has moved'):
            self.check(self.OLD)

    def applied(self, *runs, reboot=False):
        """Each run is (head, jobs), oldest first. Run 99 is the current one."""
        listed = [{'id': n, 'head_sha': head, 'created_at': f'2027-01-02T00:00:{n:02}Z'}
                  for n, (head, _) in enumerate(runs)]
        return approval.applied(
            listed, lambda run: [{'name': k, 'conclusion': v} for k, v in runs[run][1].items()],
            self.HEAD, '2027-01-01T00:00:00Z', 99, reboot)

    def test_earlier_apply_of_the_same_commit_counts(self):
        done = {'apply': 'success', 'apply-gate': 'success'}
        skipped = {'apply': 'skipped', 'apply-gate': 'failure'}
        self.assertTrue(self.applied((self.HEAD, done)))
        self.assertTrue(self.applied((self.HEAD, done), (self.HEAD, skipped)))
        self.assertFalse(self.applied())
        self.assertFalse(self.applied((self.HEAD, skipped)))
        self.assertFalse(self.applied((self.HEAD, {**done, 'apply-gate': 'failure'})))

    def test_later_apply_of_another_commit_or_failure_wins(self):
        done = {'apply': 'success', 'apply-gate': 'success'}
        # A force push back to a commit that was applied before a newer one.
        self.assertFalse(self.applied((self.HEAD, done), (self.OLD, done)))
        for result in ('failure', 'cancelled', None):
            with self.subTest(result=result):
                self.assertFalse(self.applied((self.HEAD, done), (self.HEAD, {'apply': result})))

    def test_reboot_requested_afterwards_is_not_ignored(self):
        done = {'apply': 'success', 'apply-gate': 'success', 'worker-maintenance': 'skipped'}
        self.assertFalse(self.applied((self.HEAD, done), reboot=True))
        del done['worker-maintenance']
        done['worker-maintenance / reboot'] = 'success'
        self.assertTrue(self.applied((self.HEAD, done), reboot=True))

    def test_apply_from_before_this_pull_request_is_ignored(self):
        run = {'id': 1, 'head_sha': self.HEAD, 'created_at': '2026-12-31T00:00:00Z'}
        self.assertFalse(approval.applied([run], self.fail, self.HEAD, '2027-01-01T00:00:00Z', 99, False))

    def test_gate_accepts_an_earlier_apply_but_not_a_failed_one(self):
        needs = {'detect': {'result': 'success', 'outputs': {'units': '[{"id":"talos-homelab"}]', 'suite': 'all'}},
                 'apply': {'result': 'skipped'}, 'acceptance': {'result': 'skipped'},
                 'worker-maintenance': {'result': 'skipped'}}
        units.acceptance_gate(needs, False, False, True)
        with self.assertRaisesRegex(ValueError, 'require the apply label'):
            units.acceptance_gate(needs, False, False, False)
        with self.assertRaisesRegex(ValueError, 'must succeed'):
            units.acceptance_gate(needs, True, False, True)
        needs['apply']['result'] = 'failure'
        with self.assertRaises(ValueError):
            units.acceptance_gate(needs, False, False, True)

    def test_workflow_applies_only_when_the_label_is_added(self):
        workflow = (Path(__file__).resolve().parents[2] / '.github/workflows/tofu-apply.yml').read_text()
        job = workflow.split('\n  apply:\n', 1)[1].split('\n  worker-maintenance:\n', 1)[0]
        condition = job.split('    concurrency:', 1)[0]
        self.assertIn("github.event.action == 'labeled' && github.event.label.name == 'apply'", condition)
        # Checked before any credential or deployment step.
        self.assertLess(job.index('apply_approval.py check'), job.index('talos-runner-setup'))
        remove = workflow.split('\n  remove-approval:\n', 1)[1].split('\n  detect:\n', 1)[0]
        self.assertIn("github.event.action == 'synchronize'", remove)
        self.assertIn('removeLabel', remove)


class StorageSelectionTests(unittest.TestCase):
    def test_storage_runner_finishes_before_idle_capacity_preflight(self):
        workflow = Path(__file__).resolve().parents[2] / '.github/workflows/tofu-apply.yml'
        job = workflow.read_text().split('\n  apply:\n', 1)[1].split('    concurrency:', 1)[0]
        self.assertIn('needs: [detect, storage-foundation]', job)
        self.assertIn("!cancelled() && needs.detect.result == 'success'", job)
        for selected, result in [('true', 'success'), ('false', 'skipped')]:
            self.assertIn(f"needs.detect.outputs.storage == '{selected}' && "
                          f"needs.storage-foundation.result == '{result}'", job)
        self.assertIn("contains(github.event.pull_request.labels.*.name, 'apply')", job)
        self.assertIn('github.event.pull_request.head.repo.full_name == github.repository', job)

    def test_credential_recipes_select_deployment_and_full_checks(self):
        for path in ('scripts/issue-capacity-credentials.py', 'scripts/enroll-capacity-host-key.sh',
                     'scripts/quota-acceptance.py'):
            selected = units.select_units([path], units.load_units())
            self.assertEqual([unit['cloud'] for unit in selected], ['kubernetes'])
            self.assertEqual(units.acceptance_suite([path], selected), 'all')
            self.assertTrue(units.storage_checks_required([path], selected))

    def test_storage_inputs_and_tests_select_required_gate(self):
        for path in ['apps/platform/storage/collector.py', 'charts/homelab-capacity/values.yaml',
                     'scripts/tests/test_capacity.py', 'scripts/tests/storage/quota-linux.sh',
                     'scripts/install-homelab-capacity.sh', '.github/workflows/storage-foundation.yml']:
            with self.subTest(path=path):
                selected = units.select_units([path], units.load_units())
                self.assertTrue(units.storage_checks_required([path], selected))

    def test_storage_gate_rejects_skips_cancellations_and_failures(self):
        for result in ['skipped', 'cancelled', 'failure']:
            needs = {'detect': {'result': 'success', 'outputs': {'units': '[]', 'suite': 'none', 'storage': 'true'}},
                     'storage-foundation': {'result': result}}
            with self.subTest(result=result), self.assertRaisesRegex(ValueError, 'storage checks'):
                units.acceptance_gate(needs, False, False)

    def test_storage_gate_rejects_missing_job(self):
        with self.assertRaisesRegex(ValueError, 'storage checks'):
            units.acceptance_gate({'detect': {'result': 'success', 'outputs': {
                'units': '[]', 'suite': 'none', 'storage': 'true'}}}, False, False)


if __name__ == '__main__':
    unittest.main()
