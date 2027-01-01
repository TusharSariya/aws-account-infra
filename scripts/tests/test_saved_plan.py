"""Saved plans: real OpenTofu and Terragrunt, a local backend, and fakes for S3 and GitHub."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import urllib.error

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import saved_plan  # noqa: E402
import test_terragrunt  # noqa: E402

# Stands in for `aws s3api`, with the bucket's rule: an upload needs If-None-Match.
AWS = f'''#!{sys.executable}
import os, shutil, sys
from pathlib import Path
arguments = sys.argv[1:]
def value(name):
    return arguments[arguments.index(name) + 1]
assert arguments[0] == 's3api' and value('--bucket') == '{saved_plan.BUCKET}', arguments
stored = Path(os.environ['FAKE_S3']) / value('--key')
if arguments[1] == 'put-object':
    if value('--if-none-match') != '*' or stored.exists():
        sys.exit('PreconditionFailed')
    stored.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(value('--body'), stored)
else:
    shutil.copy(stored, arguments[-1])
'''
HEAD = 'a' * 40
UNIT = 'unit'


def data(name, value='var.value', extra=''):
    return f'resource "terraform_data" "{name}" {{\n  input = {value}\n{extra}}}\n'


def override(*entries):
    return json.dumps({'differs': list(entries)})


class Fixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name).resolve()
        self.state = self.tmp / 'state/terraform.tfstate'
        (self.tmp / 'aws').write_text(AWS)
        (self.tmp / 'aws').chmod(0o755)
        environment = mock.patch.dict(os.environ, {
            'PATH': f'{self.tmp}{os.pathsep}{os.environ["PATH"]}', 'FAKE_S3': str(self.tmp / 's3'),
            'GITHUB_EVENT_PATH': str(self.tmp / 'event.json')})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop('GITHUB_STEP_SUMMARY', None)
        self.comments = []
        self.labels = {'apply'}
        self.main_commit = None
        self.number = 0
        self.output = io.StringIO()

    def copy(self, main, value='one', files=None, state=None):
        """A fresh checkout of a pull request's merge commit, like each CI job gets."""
        self.number += 1
        root = self.tmp / f'copy{self.number}'
        (root / UNIT).mkdir(parents=True)
        (root / 'root.hcl').write_text(test_terragrunt.ROOT_HCL % (state or self.state))
        (root / 'values.tfvars').write_text(f'value = "{value}"\n')
        (root / UNIT / 'terragrunt.hcl').write_text(test_terragrunt.UNIT_HCL)
        (root / UNIT / 'main.tf').write_text(test_terragrunt.VARIABLE + main)
        for name, content in (files or {}).items():
            (root / UNIT / name).write_text(content)

        def git(*arguments):
            return subprocess.run(['git', '-C', str(root), '-c', 'user.name=t', '-c', 'user.email=t@t',
                                   '-c', 'commit.gpgsign=false', *arguments],
                                  check=True, capture_output=True, text=True,
                                  env={**os.environ, 'GIT_AUTHOR_DATE': '2000-01-01T00:00:00Z',
                                       'GIT_COMMITTER_DATE': '2000-01-01T00:00:00Z'}).stdout.strip()

        git('init', '-q')
        git('commit', '-q', '--allow-empty', '-m', 'main')
        self.main_commit = git('rev-parse', 'HEAD')
        git('commit', '-q', '--allow-empty', '-m', 'merge')
        return root

    def api(self, path, method='GET'):
        if method == 'DELETE':
            self.assertEqual(path, 'issues/7/labels/apply')
            if 'apply' not in self.labels:
                raise urllib.error.HTTPError(path, 404, 'Not Found', None, None)
            self.labels.remove('apply')
            return []
        if path == 'pulls/7':
            return {'state': 'open', 'head': {'sha': HEAD},
                    'labels': [{'name': name} for name in self.labels]}
        if path == 'git/ref/heads/main':
            return {'object': {'sha': self.main_commit}}
        self.assertEqual(path, 'issues/7/comments?per_page=100&page=1')
        return self.comments

    def run_script(self, root, *arguments):
        (self.tmp / 'event.json').write_text(json.dumps({
            'action': 'labeled', 'label': {'name': 'apply'},
            'pull_request': {'number': 7, 'head': {'sha': HEAD}, 'updated_at': '2030-01-02T00:00:00Z'}}))
        # OpenTofu writes to the real stdout, so only the script's own text is collected.
        with contextlib.redirect_stdout(self.output):
            saved_plan.main(list(arguments), root=root, api=self.api)

    def save(self, root):
        record = self.tmp / f'record{self.number}.json'
        self.run_script(root, 'save', '--unit', UNIT, '--record', str(record))
        return json.loads(record.read_text())

    def comment(self, *records, updated='2030-01-01T00:00:00Z'):
        self.comments.append({'id': len(self.comments) + 1, 'user': {'login': saved_plan.BOT},
                              'body': saved_plan.render(list(records)),
                              'created_at': '2030-01-01T00:00:00Z', 'updated_at': updated})
        return self.comments[-1]['body']

    def review(self, root):
        record = self.save(root)
        self.comment(record)
        return record

    def apply(self, root):
        self.run_script(root, 'apply', '--unit', UNIT)

    def refused(self, root, message):
        before = self.state.read_text() if self.state.exists() else None
        with self.assertRaises(SystemExit) as stopped:
            self.apply(root)
        self.assertIn(message, str(stopped.exception))
        self.assertEqual(self.state.read_text() if self.state.exists() else None, before)
        return self.output.getvalue()

    def deploy(self, main, **options):
        """Apply without a review, to set up what exists before the pull request."""
        test_terragrunt.terragrunt(self.copy(main, **options) / UNIT,
                                   'apply', '-input=false', '-auto-approve')

    def inputs(self):
        return {r['name']: r['instances'][0]['attributes']['input']['value']
                for r in json.loads(self.state.read_text())['resources'] if r['mode'] == 'managed'}


class SaveAndApply(Fixture):
    def test_plan_in_one_copy_and_apply_in_another(self):
        record = self.review(self.copy(data('first')))
        stored = self.tmp / 's3' / saved_plan.key_of(record)
        self.assertTrue(str(stored).endswith(f'/s3/7/{HEAD}/unit/{record["id"]}.tfplan'))
        self.apply(self.copy(data('first')))
        self.assertEqual(self.inputs(), {'first': 'one'})

    def test_planning_again_keeps_the_older_plan(self):
        root = self.copy(data('first'))
        first, second = self.save(root), self.save(root)
        self.assertNotEqual(first['id'], second['id'])
        for record in (first, second):
            self.assertTrue((self.tmp / 's3' / saved_plan.key_of(record)).exists())
        with self.assertRaises(saved_plan.PlanError):
            saved_plan.s3('put-object', saved_plan.key_of(first), '--body', str(self.tmp / 'aws'),
                          '--if-none-match', '*')

    def test_a_resource_changed_outside_opentofu_stops_the_apply(self):
        self.deploy(data('first'))
        self.review(self.copy(data('first'), value='two'))
        state = json.loads(self.state.read_text())
        # As a refresh would find it: the object differs, the state serial does not.
        for name in ('input', 'output'):
            state['resources'][0]['instances'][0]['attributes'][name]['value'] = 'by hand'
        self.state.write_text(json.dumps(state))
        report = self.refused(self.copy(data('first'), value='two'), 'Nothing was applied')
        self.assertIn('`terraform_data.first` differs in `input`, `output`', report)
        self.assertNotIn('by hand', report)

    def test_a_value_from_another_state_that_was_undone_stops_the_apply(self):
        other = self.tmp / 'other/terraform.tfstate'
        producer = 'output "shared" { value = var.value }\n'
        self.deploy(producer, value='unreviewed', state=other)
        consumer = (f'data "terraform_remote_state" "other" {{\n  backend = "local"\n'
                    f'  config  = {{ path = "{other}" }}\n}}\n'
                    + data('reader', 'data.terraform_remote_state.other.outputs.shared'))
        self.review(self.copy(consumer))
        self.deploy(producer, value='undone', state=other)
        report = self.refused(self.copy(consumer), 'Nothing was applied')
        self.assertIn('`terraform_data.reader` differs in', report)
        self.assertNotIn('unreviewed', report)

    def test_the_state_the_commit_main_and_the_file_must_not_change(self):
        record = self.review(self.copy(data('first')))
        root = self.copy(data('first'))

        real = self.main_commit
        self.main_commit = 'b' * 40
        self.refused(root, '`main` has moved')
        self.main_commit = real

        self.comments.clear()
        self.comment({**record, 'commit': 'b' * 40})
        self.refused(root, 'another commit or an older `main`')
        self.comment({**record, 'main': 'b' * 40})
        self.refused(root, 'another commit or an older `main`')

        self.comment(record)
        self.deploy(data('unrelated'))
        self.refused(root, 'Nothing was applied')
        self.assertIn('The state has changed', self.output.getvalue())

        stored = self.tmp / 's3' / saved_plan.key_of(record)
        stored.write_bytes(stored.read_bytes() + b'x')
        self.refused(root, 'reviewed checksum')

    def test_a_saved_plan_with_other_code_is_refused(self):
        # The same resource change, but a provisioner that the reviewed commit does not have.
        other = data('first', extra='  provisioner "local-exec" { command = "true" }\n')
        self.review(self.copy(other))
        report = self.refused(self.copy(data('first')), 'Nothing was applied')
        self.assertIn('configuration in the saved plan', report)

    def test_a_move_only_plan_is_applied(self):
        self.deploy(data('first'))
        moved = data('second') + 'moved {\n  from = terraform_data.first\n  to = terraform_data.second\n}\n'
        record = self.review(self.copy(moved))
        self.assertEqual(record['lines'], [['move', 'terraform_data.second', 'terraform_data.first']])
        self.apply(self.copy(moved))
        self.assertEqual(self.inputs(), {'second': 'one'})

    def test_an_import_only_plan_is_applied(self):
        imported = ('resource "terraform_data" "first" {}\n'
                    'import {\n  to = terraform_data.first\n  id = "existing"\n}\n')
        record = self.review(self.copy(imported))
        self.assertEqual(record['lines'], [['import', 'terraform_data.first', '']])
        self.apply(self.copy(imported))
        self.assertIn('terraform_data', self.state.read_text())

    def test_a_replacement_and_a_forget_are_listed(self):
        trigger = data('first', extra='  triggers_replace = var.value\n')
        self.deploy(trigger + data('second'))
        forgotten = 'removed {\n  from = terraform_data.second\n}\n'
        record = self.review(self.copy(trigger + forgotten, value='two'))
        self.assertEqual(record['lines'], [['REPLACE', 'terraform_data.first', ''],
                                           ['FORGET', 'terraform_data.second', '']])
        self.apply(self.copy(trigger + forgotten, value='two'))
        self.assertEqual(self.inputs(), {'first': 'two'})

    def test_an_empty_plan_is_not_applied(self):
        self.deploy(data('first'))
        self.assertEqual(self.review(self.copy(data('first')))['lines'], [])
        before = self.state.read_text()
        self.apply(self.copy(data('first')))
        self.assertIn('nothing to apply', self.output.getvalue())
        self.assertEqual(self.state.read_text(), before)

    def test_a_plan_that_builds_a_file_is_refused(self):
        build = ('terraform {\n  required_providers {\n'
                 '    external = { source = "hashicorp/external", version = "2.3.5" }\n  }\n}\n'
                 'data "external" "build" {\n  program = ["sh", "-c", '
                 '"echo built > \'${path.module}/package.zip\'; echo {}"]\n}\n')
        with self.assertRaises(SystemExit) as stopped:
            self.save(self.copy(build))
        self.assertIn('package.zip', str(stopped.exception))
        self.assertFalse((self.tmp / 's3').exists())


class Override(Fixture):
    STAMP = data('stamp', '{ at = plantimestamp(), value = var.value }')

    def review_later(self, main, files=None, **options):
        """Review a plan, then wait for plantimestamp() to move on."""
        record = self.review(self.copy(main, files=files, **options))
        time.sleep(1.1)
        return record

    def test_a_time_stops_the_apply_unless_listed(self):
        self.review_later(self.STAMP)
        report = self.refused(self.copy(self.STAMP), 'Nothing was applied')
        self.assertIn('`terraform_data.stamp` differs in `input.at`', report)

    def test_a_listed_attribute_and_output_may_differ(self):
        main = self.STAMP + 'output "when" { value = plantimestamp() }\n'
        files = {saved_plan.OVERRIDE: override(
            {'address': 'terraform_data.stamp', 'attributes': ['input.at'], 'reason': 'build time'},
            {'output': 'when', 'reason': 'build time'},
            {'address': 'terraform_data.gone', 'attributes': ['input'], 'reason': 'stale'})}
        record = self.review_later(main, files)
        self.assertEqual(record['unmatched'], ['terraform_data.gone'])
        self.assertIn('matches nothing', self.comments[-1]['body'])
        self.assertIn('May differ when planned again', self.comments[-1]['body'])
        self.apply(self.copy(main, files=files))
        self.assertIn('stamp', self.inputs())

    def test_it_does_not_cover_another_attribute_or_resource(self):
        main = self.STAMP + data('other', 'plantimestamp()')
        files = {saved_plan.OVERRIDE: override(
            {'address': 'terraform_data.stamp', 'attributes': ['input.value'], 'reason': 'wrong one'})}
        self.review_later(main, files)
        report = self.refused(self.copy(main, files=files), 'Nothing was applied')
        self.assertIn('`terraform_data.stamp` differs in `input.at`', report)
        self.assertIn('`terraform_data.other` differs in `input`', report)

    def test_a_bad_file_is_refused(self):
        for bad in (override({'address': 'terraform_data.stamp', 'attributes': ['input']}),
                    override({'address': 'terraform_data.stamp', 'attributes': [], 'reason': 'all'}),
                    override({'output': 'when', 'reason': ' '}), '{}'):
            with self.subTest(bad=bad), self.assertRaises(SystemExit) as stopped:
                self.save(self.copy(self.STAMP, files={saved_plan.OVERRIDE: bad}))
            self.assertIn('expected form', str(stopped.exception))


def plan(*resources, outputs=None, **extra):
    return {'json': {'resource_changes': list(resources), 'output_changes': outputs or {}, **extra},
            'config': {}, 'serial': 1, 'lineage': 'x'}


def change(actions=('update',), before=None, after=None, address='a.b', **extra):
    fields = {name: extra.pop(name) for name in ('previous_address',) if name in extra}
    return {'address': address, **fields,
            'change': {'actions': list(actions), 'before': before, 'after': after, **extra}}


LISTED = {('resource', 'a.b'): (['x'], 'r'), ('output', 'o'): ([], 'r')}


class Comparing(unittest.TestCase):
    def differs(self, old, new, overrides=LISTED):
        return ' '.join(saved_plan.compare(plan(old), plan(new), overrides))

    def test_the_override_never_hides_what_happens_to_a_resource(self):
        base = change(before={'x': 1}, after={'x': 2})
        for other in (change(['create'], after={'x': 2}), change(['delete'], before={'x': 1}),
                      change(['delete', 'create'], {'x': 1}, {'x': 2}), change(['forget'], {'x': 1}),
                      change(['no-op'], {'x': 1}, {'x': 1}),
                      change(before={'x': 1}, after={'x': 2}, previous_address='a.old'),
                      change(before={'x': 1}, after={'x': 2}, importing={'id': 'i'}),
                      change(before={'x': 1}, after={'x': 2}, replace_paths=[['x']]),
                      change(before={'x': 1}, after={'x': 2}, after_sensitive={'x': True}),
                      change(before={'x': 1}, after={'x': 2}, before_sensitive={'x': True})):
            with self.subTest(other=other):
                self.assertTrue(self.differs(base, other))
        self.assertFalse(self.differs(base, change(before={'x': 1}, after={'x': 3})))

    def test_outputs(self):
        def outputs(**fields):
            return plan(outputs={'o': {'actions': ['update'], 'before': 1, 'after': 2, **fields}})

        self.assertTrue(saved_plan.compare(outputs(), outputs(after=3), {}))
        self.assertFalse(saved_plan.compare(outputs(), outputs(after=3), LISTED))
        self.assertTrue(saved_plan.compare(outputs(), outputs(actions=['delete']), LISTED))
        self.assertTrue(saved_plan.compare(outputs(), outputs(after_sensitive=True), LISTED))
        self.assertTrue(saved_plan.compare(outputs(), plan(), LISTED))

    def test_variables(self):
        secret = {'root_module': {'variables': {'token': {'sensitive': True}}}}

        def planned(token, name):
            return plan(configuration=secret, variables={'token': {'value': token}, 'name': {'value': name}})

        self.assertFalse(saved_plan.compare(planned('1', 'n'), planned('2', 'n'), {}))
        self.assertTrue(saved_plan.compare(planned('1', 'n'), planned('1', 'm'), {}))

    def test_what_is_not_a_change(self):
        old = plan(change(['no-op'], {'seen': 1}, {'seen': 1}), timestamp='1')
        new = plan(change(['no-op'], {'seen': 2}, {'seen': 2}), timestamp='2')
        self.assertFalse(saved_plan.compare(old, new, {}))

    def test_no_sensitive_value_or_key_is_printed(self):
        secret = {'env': {'SECRET-KEY': 'SECRET-VALUE'}, 'list': ['SECRET-ITEM']}
        changed = {'env': {'SECRET-OTHER': 'SECRET-NEW'}, 'list': ['SECRET-TWO']}
        # Marked sensitive in only one of the two plans.
        old = change(after=secret, after_sensitive={'env': True, 'list': [True]})
        new = change(after=changed)
        for first, second in ((old, new), (new, old)):
            report = self.differs(first, second, {})
            self.assertIn('`env`', report)
            self.assertNotIn('SECRET', report)
        loaded = plan(old, outputs={'o': {'actions': ['create'], 'after': 'SECRET'}})
        loaded['json']['resource_changes'][0]['change']['replace_paths'] = [['env', 'SECRET-KEY']]
        record = saved_plan.describe(loaded, 'f', {})
        self.assertNotIn('SECRET', json.dumps(record))


class Comment(Fixture):
    def record(self, **fields):
        return {'unit': 'live/x', 'pr': 7, 'commit': HEAD, 'main': 'b' * 40, 'id': 'c' * 32,
                'sha256': 'd' * 64, 'serial': 0, 'lineage': '', 'lines': [], 'hidden': 0,
                'allowed': [], 'unmatched': [], **fields}

    def test_ids_checksums_and_deletes_stand_out(self):
        loaded = plan(change(['delete'], address='z.gone'), change(['create', 'delete'], address='z.new'),
                      change(['create'], address='a.made'), change(['forget'], address='z.left'))
        body = saved_plan.render([self.record(**saved_plan.describe(loaded, 'd' * 64, {}))])
        for expected in ('c' * 32, 'd' * 64, '**3 to delete, replace or forget**, other changes: 1',
                         '- **DELETE** `z.gone`', '- **REPLACE** `z.new`', '- **FORGET** `z.left`'):
            self.assertIn(expected, body)
        self.assertLess(body.index('z.gone'), body.index('a.made'))

    def test_a_long_list_keeps_every_delete(self):
        loaded = plan(*[change(['create'], address=f'a.r{i:03}') for i in range(80)],
                      change(['delete'], address='z.gone'))
        record = saved_plan.describe(loaded, 'd', {})
        self.assertEqual((len(record['lines']), record['hidden']), (51, 30))
        self.assertEqual(record['lines'][0][1], 'z.gone')

    def test_names_are_not_read_as_markdown(self):
        name = 'a.b["`\n- <!-- --> @someone **x**"]'
        body = saved_plan.render([self.record(lines=[['create', name, '']])])
        self.assertIn('- create `a.b["\\u0060\\u000a- <!-- --> @someone **x**"]`\n', body)
        self.assertNotIn('<', body.split('\n')[0].removeprefix('<!--'))
        self.comments = [{'id': 1, 'user': {'login': saved_plan.BOT}, 'body': body.replace('\n', '\r\n'),
                          'created_at': '1', 'updated_at': '1'}]
        self.assertEqual(saved_plan.reviewed(7, '2', self.api)[0]['lines'][0][1], name)

    def test_only_the_comment_that_was_there_to_approve_counts(self):
        def reviewed():
            return saved_plan.reviewed(7, '2030-01-02T00:00:00Z', self.api)

        def refused(message):
            with self.assertRaisesRegex(saved_plan.PlanError, message):
                reviewed()

        refused('no comment')
        self.comment(self.record())
        self.comments.append({'id': 9, 'user': {'login': 'someone'}, 'body': self.comments[0]['body'],
                              'created_at': '2031', 'updated_at': '2031'})
        self.assertEqual(reviewed()[0]['unit'], 'live/x')
        self.comments[0]['body'] = self.comments[0]['body'].replace('no changes', 'changes: 1')
        refused('does not match its own records')
        self.comment(self.record(), updated='2030-01-03T00:00:00Z')
        refused('changed after the `apply` label')

    def test_a_comment_that_hides_a_change_of_the_file_is_refused(self):
        record = self.review(self.copy(data('first')))
        self.comment({**record, 'lines': []})
        self.refused(self.copy(data('first')), 'does not describe the plan file')

    def test_a_new_plan_removes_the_apply_label(self):
        saved_plan.main(['unapprove', '--pr', '7'], api=self.api)
        self.assertEqual(self.labels, set())
        saved_plan.main(['unapprove', '--pr', '7'], api=self.api)  # Already gone.


if __name__ == '__main__':
    unittest.main()
