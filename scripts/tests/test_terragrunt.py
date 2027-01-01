"""Terragrunt settings, and saved plans applied through Terragrunt (local backend, no cloud)."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
# CI points this at the binary the setup action installed.
TERRAGRUNT = ([os.environ['TERRAGRUNT_BIN']] if os.environ.get('TERRAGRUNT_BIN')
              else [sys.executable, str(ROOT / 'scripts/terragrunt.py')])

ROOT_HCL = '''
terraform_binary = "tofu"

remote_state {
  backend  = "local"
  generate = { path = "backend.terragrunt.tf", if_exists = "overwrite_terragrunt" }
  config   = { path = "%s" }
}
'''
UNIT_HCL = '''
include "root" {
  path = find_in_parent_folders("root.hcl")
}

terraform {
  # Like a real unit: run from a copy of the whole repository.
  source = "${get_terragrunt_dir()}/..//unit"

  extra_arguments "var_files" {
    commands           = get_terraform_commands_that_need_vars()
    required_var_files = ["${get_terragrunt_dir()}/../values.tfvars"]
  }
}
'''
VARIABLE = 'variable "value" { type = string }\n'


def resource(name):
    return VARIABLE + f'resource "terraform_data" "{name}" {{\n  input = var.value\n}}\n'


def terragrunt(directory, *arguments, expect=0):
    result = subprocess.run([*TERRAGRUNT, *arguments], cwd=directory, text=True, capture_output=True,
                            env={**os.environ, 'TG_NON_INTERACTIVE': 'true', 'TG_NO_COLOR': 'true'})
    if result.returncode != expect:
        raise AssertionError(f'{arguments} exited {result.returncode}, not {expect}\n{result.stdout}{result.stderr}')
    return result


class SavedPlans(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name).resolve()
        self.state = self.tmp / 'state/terraform.tfstate'

    def copy(self, name, main, value='one'):
        """A fresh checkout, like the new runner that each CI job gets."""
        unit = self.tmp / name / 'unit'
        unit.mkdir(parents=True)
        (unit.parent / 'root.hcl').write_text(ROOT_HCL % self.state)
        (unit.parent / 'values.tfvars').write_text(f'value = "{value}"\n')
        (unit / 'terragrunt.hcl').write_text(UNIT_HCL)
        (unit / 'main.tf').write_text(main)
        return unit

    def plan(self, unit, expect=2):
        # Terragrunt runs tofu in a copy of the folder, so the path must be absolute.
        plan = self.tmp / f'{unit.parent.name}.tfplan'
        terragrunt(unit, 'plan', '-input=false', '-detailed-exitcode', f'-out={plan}', expect=expect)
        return plan

    def apply(self, unit, plan):
        terragrunt(unit, 'apply', '-input=false', str(plan))

    def changes(self, unit, plan):
        shown = json.loads(terragrunt(unit, 'show', '-json', str(plan)).stdout)
        return shown['resource_changes']

    def addresses(self):
        return [r['name'] for r in json.loads(self.state.read_text())['resources']]

    def test_change_planned_and_applied_in_one_copy(self):
        unit = self.copy('a', resource('first'))
        self.apply(unit, self.plan(unit))
        self.assertEqual(self.addresses(), ['first'])
        self.plan(unit, expect=0)

    def test_change_applied_from_a_second_copy(self):
        planner, applier = self.copy('plan', resource('first')), self.copy('apply', resource('first'))
        self.apply(applier, self.plan(planner))
        self.assertEqual(self.addresses(), ['first'])

    def test_apply_uses_the_saved_values_not_the_current_var_file(self):
        planner, applier = self.copy('plan', resource('first')), self.copy('apply', resource('first'), 'two')
        self.apply(applier, self.plan(planner))
        state = json.loads(self.state.read_text())
        self.assertEqual(state['resources'][0]['instances'][0]['attributes']['input']['value'], 'one')

    def test_move_only_plan(self):
        before = self.copy('before', resource('first'))
        self.apply(before, self.plan(before))
        moved = resource('second') + 'moved {\n  from = terraform_data.first\n  to   = terraform_data.second\n}\n'
        planner, applier = self.copy('plan', moved), self.copy('apply', moved)
        plan = self.plan(planner, expect=2)
        [change] = self.changes(planner, plan)
        self.assertEqual(change['change']['actions'], ['no-op'])
        self.assertEqual(change['previous_address'], 'terraform_data.first')
        self.apply(applier, plan)
        self.assertEqual(self.addresses(), ['second'])
        self.plan(applier, expect=0)

    def test_import_only_plan(self):
        imported = (VARIABLE + 'resource "terraform_data" "first" {}\n'
                    'import {\n  to = terraform_data.first\n  id = "existing"\n}\n')
        planner, applier = self.copy('plan', imported), self.copy('apply', imported)
        plan = self.plan(planner, expect=2)
        [change] = self.changes(planner, plan)
        self.assertEqual(change['change']['actions'], ['no-op'])
        self.assertEqual(change['change']['importing'], {'id': 'existing'})
        self.apply(applier, plan)
        self.assertEqual(self.addresses(), ['first'])

    def test_plan_is_refused_after_the_state_changes(self):
        unit = self.copy('a', resource('first'))
        self.apply(unit, self.plan(unit))
        (unit.parent / 'values.tfvars').write_text('value = "two"\n')
        plan = self.plan(unit)
        self.apply(unit, plan)
        stale = terragrunt(unit, 'apply', '-input=false', str(plan), expect=1)
        self.assertIn('Saved plan is stale', stale.stderr)


class Settings(unittest.TestCase):
    def test_backend_settings_match_the_units_not_yet_moved(self):
        shared = (ROOT / 'live/root.hcl').read_text()

        def setting(text, name):
            return re.search(rf'^\s*{name}\s*=\s*(\S+)$', text, re.M).group(1)

        for backend in (ROOT / 'live').rglob('backend.tf'):
            with self.subTest(backend=backend.relative_to(ROOT)):
                for name in ('bucket', 'region', 'dynamodb_table', 'encrypt'):
                    self.assertEqual(setting(backend.read_text(), name), setting(shared, name))

    def test_terragrunt_cannot_change_the_backend(self):
        shared = (ROOT / 'live/root.hcl').read_text()
        self.assertRegex(shared, r'(?m)^\s*disable_init\s*=\s*true$')
        self.assertRegex(shared, r'(?m)^\s*disable_bucket_update\s*=\s*true$')

    def test_every_state_key_is_used_once(self):
        files = [*(ROOT / 'live').rglob('state.hcl'), *(ROOT / 'live').rglob('backend.tf')]
        units = {}
        for file in files:
            if '.terragrunt-cache' not in file.parts:
                key = re.search(r'^\s*key\s*=\s*"([^"]+)"$', file.read_text(), re.M).group(1)
                units.setdefault(file.parent, set()).add(key)
        # A unit that has both files names one state.
        self.assertEqual([unit for unit, keys in units.items() if len(keys) != 1], [])
        keys = [key for unit in units.values() for key in unit]
        self.assertEqual(sorted(keys), sorted(set(keys)))

    def test_a_unit_without_a_key_fails(self):
        with tempfile.TemporaryDirectory() as temporary:
            repository = Path(temporary)
            shutil.copy(ROOT / '.terragrunt-version', repository)
            unit = repository / 'live/unit'
            unit.mkdir(parents=True)
            shutil.copy(ROOT / 'live/root.hcl', repository / 'live')
            (unit / 'terragrunt.hcl').write_text('include "root" {\n  path = find_in_parent_folders("root.hcl")\n}\n')
            for state in (None, 'locals {}\n'):
                with self.subTest(state=state):
                    if state:
                        (unit / 'state.hcl').write_text(state)
                    failed = terragrunt(unit, 'render', expect=1)
                    self.assertIn('state.hcl' if state is None else 'null value', failed.stderr)

    def test_every_var_file_is_declared(self):
        # Terragrunt does not count a var file as read, so a change to one that
        # is not marked would select nothing.
        found = json.loads(terragrunt(ROOT, 'find', '--json', '--reading').stdout)
        self.assertTrue(found)
        for unit in found:
            config = (ROOT / unit['path'] / 'terragrunt.hcl').read_text()
            used = re.findall(r'config/environments/[\w./-]+\.tfvars', config)
            with self.subTest(unit=unit['path']):
                self.assertLessEqual(set(used), set(unit['reading']))
                self.assertNotIn('optional_var_files', config)

    def test_test_unit_is_not_deployed(self):
        units = json.loads((ROOT / 'deploy-units.json').read_text())['units']
        watched = [path for unit in units for path in [unit['path'], *unit['watch']]]
        self.assertFalse([p for p in watched if 'terragrunt-test' in p or p == 'live/root.hcl'])


class Selection(unittest.TestCase):
    UNIT = 'live/aws/staging/workloads/lambda/python/squash-calendar'
    TFVARS = 'config/environments/aws/staging/squash-calendar.tfvars'
    MODULE = 'modules/aws/swimming-calendar'

    def test_a_unit_is_selected_by_its_declared_files_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            repository = Path(temporary).resolve()
            for name in ('.terragrunt-version', 'live/root.hcl', self.TFVARS):
                (repository / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(ROOT / name, repository / name)
            for name in (self.UNIT, self.MODULE):
                shutil.copytree(ROOT / name, repository / name,
                                ignore=shutil.ignore_patterns('.terra*cache', '.terraform'))

            def git(*arguments):
                subprocess.run(['git', '-C', str(repository), '-c', 'user.name=t', '-c', 'user.email=t@t',
                                '-c', 'commit.gpgsign=false', *arguments], check=True, capture_output=True)

            def selected(change, name):
                """The units Terragrunt picks for a commit that makes this change."""
                path = repository / name
                if change == 'delete':
                    path.unlink()
                elif change == 'rename':
                    path.rename(path.with_name('renamed-' + path.name))
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open('a') as file:
                        file.write('\n# changed\n')
                git('add', '-A')
                git('commit', '-qm', 'change')
                found = terragrunt(repository, 'find', '--json', '--filter', '[HEAD~1...HEAD]').stdout
                git('reset', '-q', '--hard', 'HEAD~1')
                return [unit['path'] for unit in json.loads(found)]

            git('init', '-q')
            git('add', '-A')
            git('commit', '-qm', 'base')
            for change, name in (('change', f'{self.MODULE}/main.tf'), ('add', f'{self.MODULE}/new.tf'),
                                 ('rename', f'{self.MODULE}/auth.tf'), ('delete', f'{self.MODULE}/auth.tf'),
                                 ('change', self.TFVARS), ('rename', self.TFVARS), ('delete', self.TFVARS),
                                 ('change', '.terragrunt-version')):
                with self.subTest(change=change, name=name):
                    self.assertEqual(selected(change, name), [self.UNIT])
            for name in ('modules/aws/other/main.tf', 'config/environments/aws/staging/other.tfvars',
                         'apps/lambda/python/3.14/squash-calendar/pyproject.toml', 'scripts/squash-package.py'):
                with self.subTest(undeclared=name):
                    self.assertEqual(selected('add', name), [])


if __name__ == '__main__':
    unittest.main()
