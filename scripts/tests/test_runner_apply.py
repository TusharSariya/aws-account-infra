"""Runner and queue changes from a pull request: real OpenTofu and fakes for S3, GitHub and the lock."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
import apply_approval  # noqa: E402
import runner_apply  # noqa: E402
import saved_plan  # noqa: E402


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), ROOT / f'scripts/{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


changes = load('ci-relevant-changes')
deploy = load('deploy-units')
MANAGEMENT, CACHE = 'kubernetes-homelab-management', 'kubernetes-homelab-ci'
HEAD, MAIN = 'a' * 40, 'b' * 40
REPOSITORY = 'owner/repository'
AWS = f'''#!{sys.executable}
import shutil, sys
from pathlib import Path
arguments = sys.argv[1:]
def value(name):
    return arguments[arguments.index(name) + 1]
stored = Path(__file__).parent / 's3' / value('--key')
if arguments[1] == 'put-object':
    assert value('--if-none-match') == '*' and not stored.exists()
    stored.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(value('--body'), stored)
else:
    shutil.copy(stored, arguments[-1])
'''


class PlanFlow(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name).resolve()
        (self.tmp / 'aws').write_text(AWS)
        (self.tmp / 'aws').chmod(0o755)
        environment = mock.patch.dict(os.environ, {
            'PATH': f'{self.tmp}{os.pathsep}{os.environ["PATH"]}', 'GITHUB_REPOSITORY': REPOSITORY})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop('GITHUB_STEP_SUMMARY', None)
        self.addCleanup(setattr, saved_plan, 'MARKER', saved_plan.MARKER)
        self.directory = self.tmp / 'live/kubernetes/homelab-management'
        self.directory.mkdir(parents=True)
        self.private = self.tmp / 'private'
        self.private.mkdir()
        self.configure('one')
        self.tofu('init', '-input=false')
        self.event = {'action': 'labeled', 'label': {'name': 'apply'}, 'pull_request': {
            'number': 5, 'head': {'sha': HEAD}, 'updated_at': '2027-01-02T00:00:00Z'}}
        self.live = {'state': 'open', 'head': {'sha': HEAD, 'repo': {'full_name': REPOSITORY}},
                     'labels': [{'name': 'apply'}], 'user': {'login': 'owner'}}
        self.main, self.holder, self.comments, self.deleted, self.waits = MAIN, 'pr/5', [], [], 0

    def configure(self, value):
        (self.directory / 'main.tf').write_text(
            f'resource "terraform_data" "runner" {{\n  input = "{value}"\n}}\n')

    def tofu(self, *arguments):
        return subprocess.run(['tofu', f'-chdir={self.directory}', *arguments], check=True,
                              capture_output=True, text=True).stdout

    def plan(self):
        """What homelab-ci.py leaves in its private directory."""
        plan = self.private / 'ci.tfplan'
        plan.unlink(missing_ok=True)
        self.tofu('plan', '-input=false', f'-out={plan}')
        (self.private / 'ci-record.json').write_text(
            json.dumps({'plan': runner_apply.sha(plan), 'apply': 'not-started'}))
        return plan

    def api(self, path, method='GET'):
        if method == 'DELETE':
            self.deleted.append(path)
            return []
        if path == 'pulls/5':
            return self.live
        if path == 'git/ref/heads/main':
            return {'object': {'sha': self.main}}
        assert path.startswith('issues/5/comments'), path
        return self.comments

    def lock(self, operation, request):
        assert operation == 'get-item'
        return {'Item': {'holder': {'S': self.holder}, 'rev': {'S': 'r'}}} if self.holder else {}

    def comment(self, pr, body):
        self.comments.append({'id': len(self.comments) + 1, 'user': {'login': saved_plan.BOT},
                              'body': body, 'created_at': '2027-01-01T00:00:00Z',
                              'updated_at': '2027-01-01T00:00:00Z'})

    def publish(self, *units):
        self.plan()
        with contextlib.redirect_stdout(io.StringIO()):
            for unit in units or (MANAGEMENT, CACHE):
                # One folder stands in for both roots.
                with mock.patch.object(runner_apply, 'tofu', return_value=self.show):
                    runner_apply.publish(self.tmp, unit, self.private, self.event, MAIN, self.api,
                                         self.comment)

    def show(self, *arguments, **options):
        return saved_plan.run(['tofu', f'-chdir={self.directory}', *arguments], **options)

    def ready(self, wait=None):
        def waited():
            self.waits += 1
            if wait:
                wait()
        with contextlib.redirect_stdout(io.StringIO()) as self.out:
            return runner_apply.ready(self.tmp, MANAGEMENT, self.private, self.event, MAIN,
                                      self.api, waited, self.lock)

    def stops(self, message, **options):
        with self.assertRaisesRegex((saved_plan.PlanError, ValueError), message):
            self.ready(**options)

    def test_lists_the_plan_and_removes_the_label(self):
        self.publish()
        comment, other = self.comments
        self.assertTrue(other['body'].startswith(f'<!-- runner-plan {CACHE} '))
        self.assertTrue(comment['body'].startswith(f'<!-- runner-plan {MANAGEMENT} '))
        self.assertIn('create `terraform_data.runner`', comment['body'])
        self.assertEqual(self.deleted, ['issues/5/labels/apply'] * 2)

    def test_the_reviewed_file_is_the_one_left_for_the_apply(self):
        self.publish()
        reviewed = self.plan().parent / 'ci.tfplan'
        [stored] = (self.tmp / 's3').rglob(f'{MANAGEMENT}/*.tfplan')
        self.assertTrue(self.ready())
        self.assertEqual(self.waits, 1)
        self.assertEqual(reviewed.read_bytes(), stored.read_bytes())
        self.assertEqual(json.loads((self.private / 'ci-record.json').read_text())['plan'],
                         runner_apply.sha(stored))
        self.tofu('apply', '-input=false', str(reviewed))

    def test_a_plan_without_changes_neither_waits_nor_applies(self):
        self.tofu('apply', '-input=false', '-auto-approve')
        self.publish()
        self.plan()
        self.assertFalse(self.ready())
        self.assertEqual(self.waits, 0)

    def test_a_different_plan_stops(self):
        self.publish()
        self.configure('two')
        self.plan()
        self.stops('Nothing in kubernetes-homelab-management was changed')
        self.assertIn('Planning again gave a different result', self.out.getvalue())
        self.assertEqual(self.waits, 0)

    def test_every_approval_check_runs_before_and_after_the_wait(self):
        self.publish()
        self.plan()
        changes_ = {
            'new commits': lambda: self.live['head'].update(sha='c' * 40),
            'label was removed': lambda: self.live.update(labels=[]),
            'no longer open': lambda: self.live.update(state='closed'),
            '`main` has moved': lambda: setattr(self, 'main', 'c' * 40),
            'fork never applies': lambda: self.live['head'].update(repo={'full_name': 'other/repository'}),
            'Dependabot': lambda: self.live.update(user={'login': 'dependabot[bot]'}),
            'no longer holds the apply lock': lambda: setattr(self, 'holder', None),
        }
        for message, change in changes_.items():
            for during_wait in (False, True):
                with self.subTest(message=message, during_wait=during_wait):
                    saved = (json.dumps(self.live), self.main, self.holder)
                    self.plan()
                    if during_wait:
                        self.stops(message, wait=change)
                    else:
                        change()
                        self.stops(message)
                    self.live, self.main, self.holder = json.loads(saved[0]), saved[1], saved[2]

    def test_only_the_label_starts_it(self):
        self.publish()
        self.event = {**self.event, 'action': 'synchronize'}
        self.stops('Only adding the `apply` label')

    def test_without_a_listed_plan_nothing_applies(self):
        self.plan()
        self.stops('no comment with saved plans')

    def test_a_comment_changed_after_the_label_or_for_another_commit_stops(self):
        self.publish()
        self.comments[0]['updated_at'] = '2027-01-03T00:00:00Z'
        self.stops('changed after the `apply` label')
        self.comments[0]['updated_at'] = '2027-01-01T00:00:00Z'
        self.event['pull_request']['head']['sha'] = self.live['head']['sha'] = 'c' * 40
        self.stops('another commit')

    def test_management_needs_a_listed_plan_for_ci_too(self):
        self.publish(MANAGEMENT)
        self.plan()
        self.stops('no comment with saved plans')


class RunnerWait(unittest.TestCase):
    ci = runner_apply.homelab_ci()

    def pods(self, *kinds):
        return json.dumps({'items': [{'metadata': {'name': f'pod-{i}', 'namespace': 'arc-runners',
                                                   'ownerReferences': [{'kind': kind}]},
                                      'status': {'phase': 'Running'}} for i, kind in enumerate(kinds)]})

    def wait(self, *answers):
        clock = [0]
        with mock.patch.object(self.ci, 'run', side_effect=answers) as run, \
                contextlib.redirect_stdout(io.StringIO()):
            runner_apply.wait_for_runners(
                self.ci, ['kubectl'], MANAGEMENT, seconds=40,
                sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds), clock=lambda: clock[0])
        return run.call_count

    def test_waits_for_jobs_and_ignores_listeners(self):
        busy = self.pods('AutoscalingListener', 'EphemeralRunner')
        self.assertEqual(self.wait(busy, self.pods('AutoscalingListener')), 2)

    def test_gives_up_with_the_busy_runners(self):
        busy = self.pods('AutoscalingListener', 'EphemeralRunner')
        with self.assertRaisesRegex(saved_plan.PlanError, 'still busy.*nothing in.*management.*pod-1'):
            self.wait(busy, busy, busy, busy)


class Selection(unittest.TestCase):
    def values(self, paths, held=()):
        values = changes.selection(paths, held)
        return values['runners'], values['undo'], [unit['id'] for unit in values['units']]

    def test_watched_paths_and_recorded_states_select_the_runner_units(self):
        self.assertEqual(self.values(['charts/homelab-queue/values.yaml'])[::2], ('true', []))
        self.assertEqual(self.values(['README.md']), ('false', 'false', []))
        self.assertEqual(self.values([''], [CACHE]), ('true', 'true', []))
        # Still changed, so not an undo, although no other unit is selected.
        self.assertEqual(self.values(['live/kubernetes/homelab-ci/cache.tf'], [CACHE]),
                         ('true', 'false', []))
        # Another unit reverted, the runner change kept.
        self.assertEqual(self.values(['live/kubernetes/homelab-management/main.tf'],
                                     ['aws-staging-account'])[:2], ('true', 'false'))

    def test_an_unreadable_lock_stops_a_pull_request_that_touched_them(self):
        lock = load('apply_lock')

        class Lock:
            LockError = lock.LockError

            @staticmethod
            def read():
                raise lock.LockError('denied')

        event = {'pull_request': {'number': 5, 'base': {'sha': MAIN}, 'head': {'sha': HEAD}}}
        with mock.patch.object(changes.subprocess, 'check_output',
                               return_value='charts/homelab-queue/values.yaml'):
            with self.assertRaisesRegex(SystemExit, 'denied'):
                changes.held_states(event, [], Lock)



class Undo(unittest.TestCase):
    """The apply job never applies the "ci": false runner units, so runner-undo-release frees."""

    def release(self, recorded, applied, head=HEAD):
        row = {'holder': {'S': 'pr/5'}, 'rev': {'S': 'r'}, 'states': {'SS': recorded}}
        deleted = []

        def call(operation, request):
            if operation == 'delete-item':
                deleted.append(request)
            return {'Item': row} if operation == 'get-item' else {}

        event = {'pull_request': {'number': 5, 'head': {'sha': HEAD}}}
        with contextlib.redirect_stdout(io.StringIO()):
            runner_apply.release(event, [{'id': unit} for unit in applied],
                                 lambda path: {'head': {'sha': head}}, call)
        return bool(deleted)

    def test_frees_the_lock_that_only_holds_runner_units(self):
        self.assertTrue(self.release([MANAGEMENT, CACHE], []))
        self.assertTrue(self.release([MANAGEMENT], []))

    def test_counts_what_the_apply_job_applied(self):
        recorded = ['aws-staging-account', MANAGEMENT, CACHE]
        self.assertFalse(self.release(recorded, []))
        self.assertTrue(self.release(recorded, ['aws-staging-account']))

    def test_a_state_recorded_only_by_hand_keeps_the_lock(self):
        self.assertFalse(self.release([MANAGEMENT, 'proxmox-homelab-secondary'], []))

    def test_a_newer_commit_keeps_the_lock(self):
        self.assertFalse(self.release([MANAGEMENT], [], head='c' * 40))


class MergeRule(unittest.TestCase):
    def needs(self, apply='skipped', runner='skipped', units='[]', runners='true'):
        return {'detect': {'result': 'success', 'outputs': {'units': units, 'suite': 'none',
                                                             'runners': runners}},
                'apply': {'result': apply}, 'runner-apply': {'result': runner},
                'acceptance': {'result': 'skipped'}, 'worker-maintenance': {'result': 'skipped'}}

    def test_cannot_merge_until_the_runner_units_are_applied(self):
        with self.assertRaisesRegex(ValueError, 'require the apply label'):
            deploy.acceptance_gate(self.needs(), False, False)
        for result in ('skipped', 'failure', 'cancelled'):
            with self.subTest(result=result), self.assertRaisesRegex(ValueError, 'runner and queue'):
                deploy.acceptance_gate(self.needs(runner=result), True, False)
        deploy.acceptance_gate(self.needs(runner='success'), True, False)
        deploy.acceptance_gate(self.needs(), False, False, True)
        deploy.acceptance_gate(self.needs(runners='false'), False, False)

    def test_one_of_the_two_applies_is_not_enough(self):
        units = '[{"id":"aws-staging-account"}]'
        for apply, runner in (('success', 'failure'), ('success', 'skipped'), ('failure', 'skipped'),
                              ('skipped', 'success')):
            with self.subTest(apply=apply, runner=runner), self.assertRaises(ValueError):
                deploy.acceptance_gate(self.needs(apply, runner, units), True, False)
        deploy.acceptance_gate(self.needs('success', 'success', units), True, False)
        with self.assertRaisesRegex(ValueError, 'failed or was cancelled'):
            deploy.acceptance_gate(self.needs(runner='failure', runners='false'), False, False)

    def applied(self, jobs):
        runs = [{'id': 1, 'head_sha': HEAD, 'created_at': '2027-01-02T00:00:00Z'}]
        return apply_approval.applied(
            runs, lambda run: [{'name': name, 'conclusion': result} for name, result in jobs.items()],
            HEAD, '2027-01-01T00:00:00Z', 99, False)

    def test_an_earlier_runner_apply_counts_only_when_all_of_it_succeeded(self):
        name = 'runner-apply / admission (cache, homelab-ci)'
        done = {'apply': 'skipped', 'runner-apply / contracts': 'success', name: 'success',
                'runner-apply / unlock': 'skipped', 'apply-gate': 'success'}
        self.assertTrue(self.applied(done))
        self.assertFalse(self.applied({**done, name: 'failure'}))
        self.assertFalse(self.applied({**done, 'apply': 'success', name: 'cancelled'}))
        # A plan is not an apply.
        self.assertFalse(self.applied({'runner-plan / admission (cache, homelab-ci)': 'success',
                                       'apply': 'skipped', 'runner-apply': 'skipped'}))


class Workflows(unittest.TestCase):
    def jobs(self, name):
        path = ROOT / f'.github/workflows/{name}.yml'
        return yaml.load(path.read_text(), Loader=yaml.BaseLoader)

    def test_the_label_applies_them_after_the_other_units_in_one_run(self):
        jobs = self.jobs('tofu-apply')['jobs']
        job = jobs['runner-apply']
        self.assertEqual(job['uses'], './.github/workflows/homelab-ci-admission.yml')
        self.assertEqual(job['with']['pr_mode'], 'apply')
        for part in ("github.event.action == 'labeled' && github.event.label.name == 'apply'",
                     'head.repo.full_name == github.repository', "user.login != 'dependabot[bot]'",
                     "needs.apply.result == 'success'"):
            self.assertIn(part, job['if'])
        self.assertIn('apply', job['needs'])
        self.assertIn('runner-apply', jobs['apply-gate']['needs'])
        self.assertIn('runner-apply', jobs['enable-auto-merge']['needs'])
        self.assertIn('runner-apply', jobs['acceptance']['needs'])
        self.assertEqual(jobs['runner-plan']['with'], {'pr_mode': 'plan'})
        self.assertNotIn('concurrency', jobs['runner-plan'])

    def test_the_called_workflow_cannot_wait_for_its_caller(self):
        workflow = self.jobs('homelab-ci-admission')
        group = workflow['concurrency']['group']
        self.assertTrue(group.startswith(
            "${{ inputs.pr_mode == 'apply' && format('homelab-ci-apply-{0}', github.run_id) ||"))
        self.assertIn("inputs.pr_mode == 'plan' && format('homelab-ci-pr-{0}', github.ref)", group)
        jobs = workflow['jobs']
        self.assertTrue(jobs['contracts']['runs-on'].startswith(
            "${{ !inputs.pr_mode && github.event_name == 'pull_request' && ("))
        # A called workflow whose job is skipped succeeds, so a call must never skip it.
        self.assertIn("(inputs.pr_mode != '' || needs.contracts.outputs.runners != 'true')",
                      jobs['admission']['if'])

    def test_the_undo_lock_is_freed_only_after_everything_passed(self):
        jobs = self.jobs('tofu-apply')['jobs']
        job = jobs['runner-undo-release']
        self.assertEqual(job['needs'], ['detect', 'apply', 'runner-apply', 'apply-gate'])
        for part in ("needs.detect.outputs.undo == 'true'", "needs.runner-apply.result == 'success'",
                     "needs.apply-gate.result == 'success'"):
            self.assertIn(part, job['if'])
        self.assertEqual(job['concurrency']['group'], 'tofu-apply')
        self.assertTrue(job['steps'][-1]['run'].endswith('runner_apply.py release'))
        called = (ROOT / '.github/workflows/homelab-ci-admission.yml').read_text()
        self.assertNotIn('runner_apply.py release', called)
        self.assertNotIn('release-undone', called)

    def test_order_of_the_checks_before_a_pull_request_apply(self):
        steps = self.jobs('homelab-ci-admission')['jobs']['admission']['steps']
        names = [step.get('name', step.get('uses', '')) for step in steps]
        order = ['Stop if the approval is out of date', 'Take the apply lock for the pull request',
                 'Hold application capacity during infrastructure work', 'Guard exact plan and capacity',
                 'Compare with the reviewed plan and wait for the runners',
                 'Apply saved plan and require fresh empty post-plan',
                 "Release only this run's maintenance hold"]
        self.assertEqual([name for name in names if name in order], order)
        by_name = dict(zip(names, steps))
        self.assertTrue(by_name["Release only this run's maintenance hold"]['if'].startswith('always()'))


if __name__ == '__main__':
    unittest.main()
