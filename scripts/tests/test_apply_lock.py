"""The apply lock: one holder, conditional writes, and detection of applied states.

The same cases run against a fake table and, when APPLY_LOCK_TEST_ENDPOINT points at a
local DynamoDB, against the real expressions through the AWS CLI:

  docker run -d --name apply-lock-test -p 127.0.0.1::8000 amazon/dynamodb-local
  APPLY_LOCK_TEST_ENDPOINT=http://127.0.0.1:<port> python3 -m unittest ... test_apply_lock.py
"""

import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), ROOT / f'scripts/{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


lock = load('apply_lock')
changes = load('ci-relevant-changes')
ENDPOINT = os.environ.get('APPLY_LOCK_TEST_ENDPOINT', '')
STATE_LOCK = {'LockID': {'S': 'bucket/account/terraform.tfstate'}, 'Info': {'S': 'opentofu'}}


class FakeTable:
    """Enforces the conditions the script sends. Unknown ones fail the test."""

    def __init__(self):
        self.items = {STATE_LOCK['LockID']['S']: STATE_LOCK}
        self.writes = []

    def __call__(self, operation, request):
        key = (request.get('Key') or request['Item'])['LockID']['S']
        item = self.items.get(key)
        if operation == 'get-item':
            return {'Item': copy.deepcopy(item)} if item else {}
        values = request['ExpressionAttributeValues']
        if not any(all(self.holds(term, item, values) for term in choice.split(' AND '))
                   for choice in request['ConditionExpression'].split(' OR ')):
            raise lock.Conflict('condition')
        self.writes.append(operation)
        if operation == 'delete-item':
            del self.items[key]
        elif operation == 'put-item':
            self.items[key] = copy.deepcopy(request['Item'])
        else:
            item = copy.deepcopy(item or request['Key'])
            assignments, _, added = request['UpdateExpression'].removeprefix('SET ').partition(' ADD ')
            for assignment in assignments.replace('if_not_exists(since, :now)', ':since').split(', '):
                name, value = assignment.split(' = ')
                if value == ':since':
                    item.setdefault(name, values[':now'])
                else:
                    item[name] = values[value]
            if added:
                name, value = added.split()
                item[name] = {'SS': sorted(set(item.get(name, {}).get('SS', [])) | set(values[value]['SS']))}
            self.items[key] = item
        return {}

    @staticmethod
    def holds(term, item, values):
        if term == 'attribute_not_exists(LockID)':
            return item is None
        name, value = term.split(' = ')
        return item is not None and item.get(name) == values[value]


def finished(*holders):
    return lambda holder: holder in holders


class LockCases:
    def row(self):
        return lock.read(self.call)

    def take(self, holder, states=(), done=()):
        return lock.take(holder, list(states), 'a' * 40, 'someone', self.call, finished(*done))

    def test_first_wins_and_the_other_is_told_who_holds_it(self):
        self.take('pr/1', ['aws-staging-account'])
        with self.assertRaisesRegex(lock.LockError, 'held by pr/1 .*aws-staging-account'):
            self.take('pr/2', ['aws-staging-llm-chat'])
        self.assertEqual(self.row()['holder'], 'pr/1')
        self.assertEqual(self.row()['states'], ['aws-staging-account'])

    def test_holder_continues_and_never_drops_states(self):
        first = self.take('pr/1', ['talos-homelab'])
        second = self.take('pr/1', ['kubernetes-homelab'])
        third = self.take('pr/1')
        self.assertEqual(third['states'], ['kubernetes-homelab', 'talos-homelab'])
        self.assertEqual(first['since'], third['since'])
        self.assertNotEqual(first['rev'], second['rev'])

    def test_takeover_replaces_the_states_once_the_holder_has_finished(self):
        self.take('pr/1', ['talos-homelab'])
        row = self.take('pr/2', ['aws-staging-account'], done=['pr/1'])
        self.assertEqual((row['holder'], row['states']), ('pr/2', ['aws-staging-account']))
        row = self.take('pr/3', done=['pr/2'])
        self.assertEqual((row['holder'], row['states']), ('pr/3', []))

    def test_takeover_loses_if_anything_was_written_after_the_lookup(self):
        for meanwhile, winner in (
                (lambda: self.take('pr/3', done=['pr/1']), 'pr/3'),
                # A re-run keeps its run ID, so the holder alone would not show it.
                (lambda: self.take('pr/1', ['talos-homelab']), 'pr/1')):
            self.take('pr/1', done=[self.row()['holder']] if self.row() else [])

            def looked_up(holder):
                meanwhile()
                return True

            with self.subTest(winner=winner), self.assertRaisesRegex(lock.LockError, 'first'):
                lock.take('pr/2', [], call=self.call, is_released=looked_up)
            self.assertEqual(self.row()['holder'], winner)

    def test_a_run_frees_only_its_own_lock(self):
        self.take('run/7')
        lock.free('run/8', self.call)
        self.assertEqual(self.row()['holder'], 'run/7')
        lock.free('run/7', self.call)
        self.assertIsNone(self.row())
        self.take('pr/1')
        with self.assertRaises(lock.LockError):
            lock.free('pr/1', self.call)

    def test_undo_frees_the_lock_only_when_every_recorded_state_was_applied(self):
        self.take('pr/1', ['aws-staging-account', 'talos-homelab'])
        lock.release_undone('pr/1', ['aws-staging-account'], self.call)
        self.assertEqual(self.row()['holder'], 'pr/1')
        with self.assertRaisesRegex(lock.LockError, 'not pr/2'):
            lock.release_undone('pr/2', [], self.call)
        lock.release_undone('pr/1', ['aws-staging-account', 'talos-homelab'], self.call)
        self.assertIsNone(self.row())

    def test_forced_release_needs_a_reason_and_the_shown_holder(self):
        self.take('pr/1')
        for holder, reason, message in (('pr/1', '  ', 'reason'), ('pr/2', 'stuck', 'held by pr/1')):
            with self.subTest(message=message), self.assertRaisesRegex(lock.LockError, message):
                lock.force_release(holder, reason, self.call)
        lock.force_release('pr/1', 'stuck', self.call)
        self.assertIsNone(self.row())
        with self.assertRaisesRegex(lock.LockError, 'already free'):
            lock.force_release('pr/1', 'stuck', self.call)

    def test_state_locks_in_the_same_table_are_left_alone(self):
        self.take('pr/1')
        self.take('pr/2', done=['pr/1'])
        lock.force_release('pr/2', 'stuck', self.call)
        self.assertEqual(self.call('get-item', {'TableName': lock.TABLE, 'Key': {
            'LockID': STATE_LOCK['LockID']}})['Item'], STATE_LOCK)


class FakeTableTests(LockCases, unittest.TestCase):
    def setUp(self):
        self.call = FakeTable()


@unittest.skipUnless(ENDPOINT.startswith('http://127.0.0.1:'), 'no local DynamoDB')
class LocalDynamoTests(LockCases, unittest.TestCase):
    call = staticmethod(lock.aws)

    def setUp(self):
        environment = mock.patch.dict(os.environ, {
            'AWS_ENDPOINT_URL_DYNAMODB': ENDPOINT, 'AWS_ACCESS_KEY_ID': 'local',
            'AWS_SECRET_ACCESS_KEY': 'local', 'AWS_CONFIG_FILE': os.devnull,
            'AWS_SHARED_CREDENTIALS_FILE': os.devnull})
        environment.start()
        self.addCleanup(environment.stop)
        for name in ('AWS_PROFILE', 'AWS_SESSION_TOKEN'):
            os.environ.pop(name, None)
        lock.aws('create-table', {
            'TableName': lock.TABLE, 'BillingMode': 'PAY_PER_REQUEST',
            'AttributeDefinitions': [{'AttributeName': 'LockID', 'AttributeType': 'S'}],
            'KeySchema': [{'AttributeName': 'LockID', 'KeyType': 'HASH'}]})
        self.addCleanup(lock.aws, 'delete-table', {'TableName': lock.TABLE})
        lock.aws('put-item', {'TableName': lock.TABLE, 'Item': STATE_LOCK})


class GitHubTests(unittest.TestCase):
    def released(self, holder, answer):
        def api(path):
            if isinstance(answer, Exception):
                raise answer
            return answer
        return lock.released(holder, api)

    def test_only_a_clear_answer_frees_the_lock(self):
        merged = {'merged': True, 'base': {'ref': 'main'}}
        self.assertTrue(self.released('pr/1', merged))
        self.assertTrue(self.released('run/1', {'status': 'completed'}))
        for holder, answer in (
                ('pr/1', {'merged': False, 'state': 'closed', 'base': {'ref': 'main'}}),
                ('pr/1', {**merged, 'base': {'ref': 'other'}}),
                ('pr/1', {**merged, 'merged': 'true'}),
                ('pr/1', {}), ('pr/1', None), ('pr/1', OSError('down')),
                ('run/1', {'status': 'in_progress'}), ('run/1', {'status': 'queued'}),
                ('run/1', ValueError('not JSON')),
                ('owner', merged), ('pr/0', merged), ('pr/1/../2', merged)):
            with self.subTest(holder=holder, answer=answer):
                self.assertFalse(self.released(holder, answer))

    def test_unreadable_table_or_row_is_an_error_not_a_free_lock(self):
        def denied(operation, request):
            raise lock.LockError('denied')
        with self.assertRaises(lock.LockError):
            lock.read(denied)
        with self.assertRaisesRegex(lock.LockError, 'expected form'):
            lock.read(lambda *_: {'Item': {'LockID': lock.KEY['LockID']}})


class CommandTests(unittest.TestCase):
    UNITS = json.dumps([{'id': 'aws-staging-account'}])

    def setUp(self):
        self.call = FakeTable()

    def run_command(self, *argv, state='open'):
        lock.main(list(argv), self.call, lambda path: {'state': state, 'merged': False})

    def test_take_records_the_selected_states(self):
        self.run_command('take', '--pr', '5', '--units-json', self.UNITS)
        self.assertEqual(lock.read(self.call)['states'], ['aws-staging-account'])

    def test_closed_pull_request_cannot_take_it(self):
        with self.assertRaisesRegex(SystemExit, 'not open'):
            self.run_command('take', '--pr', '5', state='closed')
        self.assertIsNone(lock.read(self.call))

    def test_stale_selection_stops_before_applying(self):
        self.run_command('take', '--pr', '5', 'talos-homelab')
        with self.assertRaisesRegex(SystemExit, 'talos-homelab was applied under this lock'):
            self.run_command('take', '--pr', '5', '--units-json', self.UNITS)
        # A refused run records nothing. Otherwise neither workflow could undo the other's states.
        self.assertEqual(lock.read(self.call)['states'], ['talos-homelab'])
        # CI never applies this one, so a hand apply of it does not stop CI.
        self.assertEqual(lock.unplanned(['proxmox-homelab-secondary'], []), [])


class DetectionTests(unittest.TestCase):
    EVENT = {'pull_request': {'number': 5, 'base': {'sha': 'HEAD'}, 'head': {'sha': 'HEAD'}}}

    def held(self, row=None, error=False, paths=(), history=()):
        class Lock:
            LockError = lock.LockError

            @staticmethod
            def read():
                if error:
                    raise lock.LockError('denied')
                return row
        with mock.patch.object(changes.subprocess, 'check_output', return_value='\n'.join(history)):
            return changes.held_states(self.EVENT, list(paths), Lock)

    def test_only_the_holder_gets_the_recorded_states(self):
        row = {'holder': 'pr/5', 'states': ['talos-homelab']}
        self.assertEqual(self.held(row), ['talos-homelab'])
        self.assertEqual(self.held({**row, 'holder': 'pr/6'}), [])
        self.assertEqual(self.held({**row, 'holder': 'run/5'}), [])
        self.assertEqual(self.held(None), [])

    def test_unreadable_lock_stops_only_pull_requests_that_touched_a_state(self):
        self.assertEqual(self.held(error=True, paths=['docs/a.md'], history=['README.md']), [])
        changed = 'live/aws/staging/account/main.tf'
        with self.assertRaisesRegex(SystemExit, 'denied'):
            self.held(error=True, paths=[changed])
        # A full revert changes nothing overall, but its commits did.
        with self.assertRaisesRegex(SystemExit, 'denied'):
            self.held(error=True, history=[changed])

    def test_full_revert_still_plans_and_applies_the_recorded_states(self):
        values = changes.selection([''], ['talos-homelab', 'aws-staging-account'])
        self.assertEqual([u['id'] for u in values['units']], ['aws-staging-account', 'talos-homelab'])
        self.assertEqual([u['id'] for u in values['aws_units']], ['aws-staging-account'])
        self.assertEqual((values['undo'], values['suite'], values['storage']), ('true', 'all', 'true'))
        self.assertIn('live/talos/homelab', values['terraform_dirs'])

    def test_a_dropped_state_is_added_and_the_pull_request_is_not_an_undo(self):
        values = changes.selection(['config/environments/aws/staging/llm-chat.tfvars'],
                                   ['aws-staging-account'])
        self.assertEqual([u['id'] for u in values['units']],
                         ['aws-staging-account', 'aws-staging-llm-chat'])
        self.assertEqual(values['undo'], 'false')
        self.assertEqual(changes.selection([''])['undo'], 'false')

    def test_hand_only_states_are_not_selected_and_unknown_ones_stop(self):
        self.assertEqual(changes.selection([''], ['proxmox-homelab-secondary'])['units'], [])
        with self.assertRaisesRegex(ValueError, 'missing from deploy-units.json: gone'):
            changes.selection([''], ['gone'])

    def test_states_of_the_units_workflow_are_left_to_it(self):
        values = changes.selection([''], ['live/aws/staging/terragrunt-test'])
        self.assertEqual((values['units'], values['undo']), ([], 'false'))


class InfraScriptTests(unittest.TestCase):
    def infra(self, *arguments, pr='5', unit='aws-staging-account'):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('aws', 'tofu', 'terragrunt'):
                tool = root / name
                # get-item must answer with our own row for the script to report it.
                row = json.dumps({'Item': {'holder': {'S': 'pr/5'}, 'rev': {'S': 'r'}}})
                answer = f"\ncase \"$2\" in get-item) echo '{row}' ;; esac" if name == 'aws' else ''
                tool.write_text(f'#!/bin/sh\necho "{name} $*" >> "{root}/log"{answer}\n')
                tool.chmod(0o755)
            pulls = root / 'repos' / lock.REPOSITORY / 'pulls'
            pulls.mkdir(parents=True)
            (pulls / '5').write_text('{"state": "open"}')
            env = {'PATH': f"{root}{os.pathsep}{os.environ['PATH']}", 'GITHUB_API_URL': f'file://{root}',
                   'HOME': directory, 'TERRAGRUNT_BIN': 'terragrunt'}
            if pr:
                env['APPLY_PR'] = pr
            done = subprocess.run([str(ROOT / 'scripts/infra.sh'), unit, *arguments],
                                  env=env, capture_output=True, text=True)
            log = (root / 'log').read_text().splitlines() if (root / 'log').exists() else []
            return done, [' '.join(line.split()[:3]) for line in log]

    def test_changing_subcommands_take_the_lock_before_tofu(self):
        for arguments in (['apply'], ['destroy'], ['import', 'a', 'b'], ['refresh'], ['taint', 'a'],
                          ['untaint', 'a'], ['state', 'rm', 'a'], ['state', 'mv', 'a', 'b'],
                          ['state', 'push', 'f'], ['workspace', 'delete', 'x']):
            with self.subTest(arguments=arguments):
                done, log = self.infra(*arguments)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertTrue(log[0].startswith('aws dynamodb update-item'), log)
                self.assertTrue(log[-1].startswith('tofu ' + arguments[0]), log)

    def test_reading_subcommands_need_no_pull_request(self):
        for arguments in (['plan'], ['init'], ['validate'], ['output'], ['console'], ['state', 'list'],
                          ['state', 'show', 'a'], ['state', 'pull'], ['workspace', 'list']):
            with self.subTest(arguments=arguments):
                done, log = self.infra(*arguments, pr=None)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual([line.split()[0] for line in log], ['tofu'])

    def test_a_terragrunt_unit_is_named_by_its_folder(self):
        unit = 'live/aws/staging/terragrunt-test'
        for arguments, expected in ((['plan'], ['terragrunt plan']),
                                    (['apply'], ['aws dynamodb update-item', 'aws dynamodb get-item',
                                                 'terragrunt apply'])):
            done, log = self.infra(*arguments, unit=unit + '/', pr='5')
            self.assertEqual((done.returncode, log), (0, expected), done.stderr)

    def test_missing_or_bad_pull_request_number_stops_before_anything(self):
        for pr in (None, 'abc', '0'):
            with self.subTest(pr=pr):
                done, log = self.infra('apply', pr=pr)
                self.assertEqual((done.returncode, log), (2, []))
                self.assertIn('APPLY_PR', done.stderr)


class WorkflowTests(unittest.TestCase):
    def job(self, workflow, name, until):
        text = (ROOT / '.github/workflows' / workflow).read_text()
        return text.split(f'\n  {name}:\n', 1)[1].split(f'\n  {until}:\n', 1)[0]

    def test_apply_takes_the_lock_before_anything_changes_and_keeps_it(self):
        job = self.job('tofu-apply.yml', 'apply', 'worker-maintenance')
        take = job.index('apply_lock.py take')
        self.assertLess(job.index('vars.TOFU_APPLY_ROLE_ARN'), take)
        for change in ('host-power-hold', 'proxmox-ci-check.py', 'tofu -chdir', 'supabase-unit.py',
                       'talos-deploy', 'kubernetes-deploy'):
            self.assertLess(take, job.index(change), change)
        # Checked again once the lock is visible to a newer push.
        self.assertLess(take, job.rindex('apply_approval.py check'))
        self.assertIn('--units-json "$UNITS_JSON"', job)
        self.assertNotIn('apply_lock.py free', job)
        self.assertNotIn('force-release', job)
        self.assertEqual(job.count('release-undone'), 1)
        self.assertIn("if: needs.detect.outputs.undo == 'true'", job)
        self.assertLess(job.index('mode: apply'), job.index('release-undone'))
        self.assertIn('group: tofu-apply\n      cancel-in-progress: false', job)

    def test_units_takes_the_lock_before_it_applies(self):
        lock_job, apply_job = self.job('units.yml', 'lock', 'apply'), self.job('units.yml', 'apply', 'unlock')
        self.assertLess(lock_job.index('saved_plan.py to-apply'), lock_job.index('apply_lock.py take'))
        self.assertIn('needs: [planner, lock]', apply_job)
        self.assertIn('needs: [planner, lock, apply]', self.job('units.yml', 'unlock', 'units-gate'))

    def test_units_gate_passes_only_if_every_needed_job_did(self):
        step = self.job('units.yml', 'units-gate', 'enable-auto-merge').split('        run: |\n', 1)[1]
        script = step.split('      - uses:', 1)[0]
        ok = {'PLANNER': 'success', 'UNITS': '[1]', 'UNDO': 'false', 'CHANGED': '[1]'}
        push = {**ok, 'ACTION': 'synchronize', 'PLAN': 'success'}
        label = {**ok, 'ACTION': 'labeled', 'LOCK': 'success', 'APPLY': 'success'}
        nothing = {**label, 'CHANGED': '[]', 'APPLY': 'skipped'}
        for values, passes in (
                (push, True), ({**push, 'PLAN': 'failure'}, False), ({**push, 'PLAN': 'skipped'}, False),
                ({**push, 'PLANNER': 'cancelled'}, False), ({**push, 'PLANNER': 'skipped', 'UNITS': ''}, False),
                ({**push, 'UNITS': '[]', 'PLAN': 'skipped'}, True),
                (label, True), ({**label, 'APPLY': 'failure'}, False), ({**label, 'APPLY': 'skipped'}, False),
                ({**label, 'LOCK': 'failure', 'APPLY': 'skipped'}, False), (nothing, True),
                ({**label, 'UNDO': 'true'}, False), ({**label, 'UNDO': 'true', 'UNLOCK': 'success'}, True),
                ({**nothing, 'UNDO': 'true', 'UNLOCK': 'failure'}, False)):
            with self.subTest(values=values):
                env = {**dict.fromkeys(('PLAN', 'LOCK', 'APPLY', 'UNLOCK'), 'skipped'), **values}
                done = subprocess.run(['bash', '-e', '-c', script], env={**env, 'PATH': os.environ['PATH']})
                self.assertEqual(done.returncode == 0, passes)

    def test_plan_and_apply_detect_from_the_same_lock_with_the_plan_role(self):
        for workflow, after in (('tofu-plan.yml', 'plan'), ('tofu-apply.yml', 'apply')):
            job = self.job(workflow, 'detect', after)
            with self.subTest(workflow=workflow):
                self.assertIn('APPLY_LOCK: read', job)
                self.assertIn('vars.TOFU_PLAN_ROLE_ARN', job)
                self.assertNotIn('TOFU_APPLY_ROLE_ARN', job)
                self.assertIn('continue-on-error: true', job)


if __name__ == '__main__':
    unittest.main()
