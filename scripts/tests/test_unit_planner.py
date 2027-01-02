"""The planner of units.yml, on a made-up repository with real Terragrunt and git."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
import saved_plan  # noqa: E402
import unit_planner  # noqa: E402


class Planner(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        (self.root / 'scripts').mkdir()
        shutil.copy(ROOT / 'scripts/deploy-units.py', self.root / 'scripts')
        self.listed('live/old')
        self.write('README.md', '')
        self.write('live/old/main.tf', '')
        self.write('config/environments/base.tfvars', '')
        # service needs base, and edge needs service.
        self.unit('base', declares='config/environments/base.tfvars')
        self.unit('service', needs='base')
        self.unit('edge', needs='service')
        self.unit('alone')
        self.git('init', '-q')
        self.commit()

    def git(self, *arguments):
        subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', '-c', 'commit.gpgsign=false',
                        *arguments], cwd=self.root, check=True, capture_output=True)

    def commit(self):
        self.git('add', '-A')
        self.git('commit', '-q', '--allow-empty', '-m', 'x')

    def write(self, name, text):
        (self.root / name).parent.mkdir(parents=True, exist_ok=True)
        (self.root / name).write_text(text)

    def listed(self, *paths):
        self.write('deploy-units.json', json.dumps({'units': [
            {'id': path, 'path': path, 'ci': True, 'dependencies': [], 'watch': [path + '/']}
            for path in paths]}))

    def unit(self, name, needs=None, declares=None):
        text = f'dependency "needed" {{\n  config_path = "../{needs}"\n}}\n' if needs else ''
        if declares:
            text += f'locals {{\n  file = mark_as_read("${{get_repo_root()}}/{declares}")\n}}\n'
        self.write(f'live/{name}/terragrunt.hcl', text)
        self.write(f'live/{name}/main.tf', '')

    def change(self, *names):
        for name in names:
            self.write(name, '# changed\n')
        self.commit()

    def selected(self, **options):
        units, self.undo = unit_planner.select(self.root, **{'stages': 9, **options})
        return {unit['id'].removeprefix('live/'): unit['stage'] for unit in units}

    def refused(self, message, **options):
        with self.assertRaisesRegex(saved_plan.PlanError, message):
            self.selected(**options)

    def test_a_changed_unit_and_those_that_need_it_in_order(self):
        self.change('config/environments/base.tfvars', 'live/alone/main.tf')
        self.assertEqual(self.selected(), {'base': 1, 'alone': 1, 'service': 2, 'edge': 3})
        self.refused('1 stage.* later one: live/service, live/edge', stages=1)

    def test_a_dependency_that_the_pull_request_adds_gives_the_order(self):
        self.unit('alone', needs='edge')
        self.change('live/edge/main.tf')
        self.assertEqual(self.selected(), {'edge': 1, 'alone': 2})

    def test_applied_units_stay_selected_until_the_lock_is_freed(self):
        self.change('README.md')
        self.assertEqual(self.selected(held=['live/alone']), {'alone': 1})
        self.assertTrue(self.undo)
        self.change('live/base/main.tf')
        self.assertIn('alone', self.selected(held=['live/alone']))
        self.assertFalse(self.undo)
        # Applied by tofu-apply under the same lock.
        self.refused('Split this pull request.*live/old in tofu-plan', held=['live/old'])
        self.change('README.md')
        self.assertEqual(self.selected(held=['live/old']), {})
        self.refused('were removed.*live/gone', held=['live/gone'])

    def test_a_change_that_no_unit_uses(self):
        self.change('README.md')
        self.assertEqual(self.selected(), {})

    def test_units_of_both_workflows_are_split(self):
        self.change('live/old/main.tf')
        self.assertEqual(self.selected(), {})
        self.change('live/old/main.tf', 'live/alone/new.tf')
        self.assertEqual(self.selected(), {'alone': 1})  # Only the last commit counts.
        self.write('live/old/main.tf', '')
        self.change('live/alone/main.tf')
        self.refused('Split this pull request.*live/alone here, and live/old in tofu-plan')

    def test_a_unit_with_two_owners(self):
        self.listed('live/old', 'live/alone')
        self.change('live/alone/main.tf')
        self.refused('same unit.*live/alone')

    def test_a_removed_unit(self):
        self.git('rm', '-rq', 'live/alone')
        self.commit()
        self.refused('were removed.*live/alone')

    def test_a_unit_that_terragrunt_leaves_out(self):
        self.write('.terragrunt-filters', '!./live/alone\n')
        self.change('live/alone/main.tf')
        self.refused('leaves out.* live/alone$')


if __name__ == '__main__':
    unittest.main()
