"""Saved plans: real OpenTofu and Terragrunt, a local backend, and fakes for S3 and GitHub."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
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

    def copy(self, main, value='one', state=None):
        """A fresh checkout of a pull request's merge commit, like each CI job gets."""
        self.number += 1
        root = self.tmp / f'copy{self.number}'
        (root / UNIT).mkdir(parents=True)
        (root / 'root.hcl').write_text(test_terragrunt.ROOT_HCL % (state or self.state))
        (root / 'values.tfvars').write_text(f'value = "{value}"\n')
        (root / UNIT / 'terragrunt.hcl').write_text(test_terragrunt.UNIT_HCL)
        (root / UNIT / 'main.tf').write_text(test_terragrunt.VARIABLE + main)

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

    def stale(self, root):
        """OpenTofu itself must refuse the saved plan. It writes to the real stderr."""
        before = self.state.read_text()
        with tempfile.TemporaryFile('w+') as errors:
            stderr = os.dup(2)
            os.dup2(errors.fileno(), 2)
            try:
                with self.assertRaisesRegex(SystemExit, 'failed with exit code 1'):
                    self.apply(root)
            finally:
                os.dup2(stderr, 2)
                os.close(stderr)
            errors.seek(0)
            self.assertIn('Saved plan is stale', errors.read())
        self.assertEqual(self.state.read_text(), before)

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

    def test_a_changed_state_is_refused_by_opentofu(self):
        # The state does not exist when the plan is made.
        self.review(self.copy(data('first')))
        self.deploy(data('unrelated'))
        self.stale(self.copy(data('first')))

        # It exists, and the plan changes nothing.
        self.comments.clear()
        self.assertEqual(self.review(self.copy(data('unrelated')))['lines'], [])
        self.deploy(data('unrelated'), value='two')
        self.stale(self.copy(data('unrelated')))

    def test_the_commit_main_and_the_file_must_not_change(self):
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
        stored = self.tmp / 's3' / saved_plan.key_of(record)
        stored.write_bytes(stored.read_bytes() + b'x')
        self.refused(root, 'reviewed checksum')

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

    def test_only_reviewed_units_with_changes_are_applied(self):
        def to_apply(*units):
            self.output.truncate(self.output.seek(0))
            self.run_script(root, 'to-apply', '--units-json', json.dumps([{'id': u} for u in units]))
            return self.output.getvalue().strip()

        self.deploy(data('first'))
        root = self.copy(data('first').replace('first', 'second')
                         + 'moved {\n  from = terraform_data.first\n  to = terraform_data.second\n}\n')
        moved = self.save(root)
        empty = {**moved, 'unit': 'other', 'lines': []}
        self.comment(moved, empty)
        self.assertEqual(to_apply(UNIT, 'other'), f'units=[{{"id": "{UNIT}"}}]')
        with self.assertRaisesRegex(SystemExit, 'does not list the units selected now'):
            to_apply(UNIT)

        for record in (moved, empty):
            (self.tmp / f'{record["unit"]}.json').write_text(json.dumps(record))
        self.run_script(root, 'pending', str(self.tmp / 'other.json'))
        with self.assertRaisesRegex(SystemExit, f'Not applied: {UNIT}$'):
            self.run_script(root, 'pending', str(self.tmp / 'other.json'), str(self.tmp / f'{UNIT}.json'))

    def test_an_empty_plan_changes_nothing(self):
        self.deploy(data('first'))
        self.assertEqual(self.review(self.copy(data('first')))['lines'], [])
        before = self.state.read_text()
        self.apply(self.copy(data('first')))
        self.assertEqual(self.state.read_text(), before)

    def test_a_plan_that_builds_a_file_is_refused(self):
        build = ('terraform {\n  required_providers {\n'
                 '    external = { source = "hashicorp/external", version = "2.3.5" }\n  }\n}\n'
                 'data "external" "build" {\n  program = ["sh", "-c", '
                 '"echo built > \'${path.module}/package.zip\'; echo {}"]\n}\n')
        root = self.copy(build)
        subprocess.run(['tofu', 'providers', 'lock'], cwd=root / UNIT, check=True, capture_output=True)
        with self.assertRaises(SystemExit) as stopped:
            self.save(root)
        self.assertIn('package.zip', str(stopped.exception))
        self.assertFalse((self.tmp / 's3').exists())

    def test_a_file_that_is_not_declared_is_missing(self):
        root = self.copy(data('first', value='file("${path.module}/../notes.txt")'))
        (root / 'notes.txt').write_text('notes')
        with self.assertRaisesRegex(SystemExit, 'failed with exit code 1'):
            self.save(root)
        unit = root / UNIT / 'terragrunt.hcl'
        unit.write_text(unit.read_text().replace('locals {', 'locals {\n  notes = mark_as_read('
                                                 '"${get_terragrunt_dir()}/../notes.txt")'))
        self.assertEqual(self.save(root)['lines'][0][1], 'terraform_data.first')

    def test_code_that_hides_a_missing_file_is_refused(self):
        root = self.copy(data('first', value='length(fileset("${path.module}/../notes", "*"))'))
        with self.assertRaisesRegex(SystemExit, 'unit/main.tf can hide a file'):
            self.save(root)

    def test_the_copy_holds_the_units_it_depends_on(self):
        root = self.copy(data('first'))
        (root / 'base').mkdir()
        (root / 'base/terragrunt.hcl').write_text('')
        (root / 'other.txt').write_text('')
        unit = root / UNIT / 'terragrunt.hcl'
        unit.write_text(unit.read_text() + 'dependency "base" {\n  config_path = "../base"\n}\n')
        with saved_plan.declared_copy(root, UNIT) as copy:
            self.assertEqual({str(path.relative_to(copy)) for path in copy.rglob('*')
                              if path.is_file() and '.git' not in path.parts},
                             {'root.hcl', 'values.tfvars', 'unit/main.tf', 'unit/terragrunt.hcl',
                              'base/terragrunt.hcl'})


def plan(*resources, outputs=None):
    return {'resource_changes': list(resources), 'output_changes': outputs or {}}


def change(actions, address, **extra):
    return {'address': address, 'change': {'actions': list(actions), **extra}}


class Comment(Fixture):
    def record(self, **fields):
        return {'unit': 'live/x', 'pr': 7, 'commit': HEAD, 'main': 'b' * 40, 'id': 'c' * 32,
                'sha256': 'd' * 64, 'lines': [], 'hidden': 0, **fields}

    def test_ids_checksums_and_deletes_stand_out(self):
        loaded = plan(change(['delete'], address='z.gone'), change(['create', 'delete'], address='z.new'),
                      change(['create'], address='a.made'), change(['forget'], address='z.left'))
        body = saved_plan.render([self.record(**saved_plan.describe(loaded, 'd' * 64))])
        for expected in ('c' * 32, 'd' * 64, '**3 to delete, replace or forget**, other changes: 1',
                         '- **DELETE** `z.gone`', '- **REPLACE** `z.new`', '- **FORGET** `z.left`'):
            self.assertIn(expected, body)
        self.assertLess(body.index('z.gone'), body.index('a.made'))

    def test_a_long_list_keeps_every_delete(self):
        loaded = plan(*[change(['create'], address=f'a.r{i:03}') for i in range(80)],
                      change(['delete'], address='z.gone'))
        record = saved_plan.describe(loaded, 'd')
        self.assertEqual((len(record['lines']), record['hidden']), (21, 60))
        self.assertEqual(record['lines'][0][1], 'z.gone')

    def test_a_comment_that_github_would_refuse_is_an_error(self):
        lines = [['DELETE', 'a' * 100, '']] * 400
        with self.assertRaisesRegex(saved_plan.PlanError, 'do not fit in one comment'):
            saved_plan.render([self.record(lines=lines)])

    def test_no_value_is_listed(self):
        loaded = plan(change(['update'], 'a.b', after={'SECRET-KEY': 'SECRET'},
                             replace_paths=[['SECRET-KEY']]),
                      outputs={'o': {'actions': ['create'], 'after': 'SECRET'}})
        self.assertNotIn('SECRET', json.dumps(saved_plan.describe(loaded, 'd')))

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
