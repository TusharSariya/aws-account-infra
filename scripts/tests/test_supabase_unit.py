import importlib.util
import json
from copy import deepcopy
from pathlib import Path
import subprocess
from unittest import TestCase
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "supabase_unit", ROOT / "scripts/supabase-unit.py"
)
supabase = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(supabase)

UNITS = {
    unit["environment"]: unit
    for unit in json.loads((ROOT / "deploy-units.json").read_text())["units"]
    if unit["cloud"] == "supabase"
}
PRODUCTION_REF = "mbodjqdemlvzhbjzzjhv"
SANDBOX_REF = "bsgsghhqcveikeciqbgl"


def noop(values):
    return {"actions": ["no-op"], "before": deepcopy(values), "after": values}


def plan_for(app, ref):
    return {
        "errored": False,
        "resource_changes": [
            {
                "address": "supabase_project.app",
                "change": noop(
                    {
                        "id": ref,
                        "name": "homelab-" + app,
                        "organization_id": supabase.ORG,
                        "region": "us-east-1",
                        "instance_size": "nano",
                        "database_password": None,
                        "database_password_wo_version": 1,
                    }
                ),
            },
            {
                "address": "supabase_settings.database",
                "change": noop({"project_ref": ref, "ssl_enforcement": True}),
            },
        ],
        "output_changes": {"project_ref": noop(ref)},
    }


class SupabaseUnitTest(TestCase):
    def test_accepts_only_existing_environment_bindings(self):
        for environment, app, ref in (
            ("production", "llm-chat", PRODUCTION_REF),
            ("sandbox", "backstage", SANDBOX_REF),
        ):
            with self.subTest(environment=environment):
                with patch("builtins.print"):
                    supabase.guard(plan_for(app, ref), app)
                with self.assertRaises(ValueError):
                    supabase.guard(
                        plan_for(app, ref),
                        "backstage" if app == "llm-chat" else "llm-chat",
                    )
                self.assertEqual(UNITS[environment]["id"], "supabase-" + app)
                backend = ROOT / UNITS[environment]["path"] / "backend.tf"
                self.assertIn(
                    f'"stacks/supabase-{app}/terraform.tfstate"', backend.read_text()
                )

    def test_rejects_unapproved_project_and_settings_actions(self):
        for index in (0, 1):
            for actions in (
                ["create"],
                ["update"],
                ["delete"],
                ["delete", "create"],
                ["forget"],
            ):
                with self.subTest(index=index, actions=actions):
                    plan = plan_for("llm-chat", PRODUCTION_REF)
                    plan["resource_changes"][index]["change"]["actions"] = actions
                    with self.assertRaises(ValueError):
                        supabase.guard(plan, "llm-chat")

    def test_rejects_mismatched_or_unsafe_values_even_with_noop_actions(self):
        for index, field, value in (
            (0, "id", SANDBOX_REF),
            (0, "name", "homelab-production"),
            (0, "organization_id", "different-org"),
            (0, "region", "us-west-2"),
            (0, "instance_size", "micro"),
            (0, "database_password_wo_version", 2),
            (0, "database_password", "stored value"),
            (1, "ssl_enforcement", False),
            (1, "project_ref", SANDBOX_REF),
        ):
            with self.subTest(field=field):
                plan = plan_for("llm-chat", PRODUCTION_REF)
                change = plan["resource_changes"][index]["change"]
                change["before"][field] = change["after"][field] = value
                with self.assertRaises(ValueError):
                    supabase.guard(plan, "llm-chat")

    def test_rejects_drift_import_move_and_output_changes(self):
        for scenario in ("drift", "import", "move", "output", "extra", "incomplete"):
            with self.subTest(scenario=scenario):
                plan = plan_for("llm-chat", PRODUCTION_REF)
                resource = plan["resource_changes"][0]
                if scenario == "drift":
                    plan["resource_drift"] = [resource]
                elif scenario == "import":
                    resource["change"]["importing"] = {"id": PRODUCTION_REF}
                elif scenario == "move":
                    resource["previous_address"] = "supabase_project.old"
                elif scenario == "output":
                    plan["output_changes"]["other"] = {"actions": ["create"]}
                elif scenario == "extra":
                    plan["resource_changes"].append(resource)
                else:
                    plan["complete"] = False
                with self.assertRaises(ValueError):
                    supabase.guard(plan, "llm-chat")

    def test_exact_active_project_in_free_org_is_required(self):
        project = {
            "ref": PRODUCTION_REF,
            "organization_slug": supabase.ORG,
            "name": "homelab-llm-chat",
            "region": "us-east-1",
            "status": "ACTIVE_HEALTHY",
        }
        with patch.object(
            supabase, "api", side_effect=[{"plan": "free"}, project]
        ) as api:
            supabase.check_project("llm-chat")
        self.assertEqual(
            [call.args[0] for call in api.call_args_list],
            ["organizations/" + supabase.ORG, "projects/" + PRODUCTION_REF],
        )
        for field, value in (
            ("ref", SANDBOX_REF),
            ("organization_slug", "different-org"),
            ("status", "INACTIVE"),
        ):
            with (
                self.subTest(field=field),
                patch.object(
                    supabase,
                    "api",
                    side_effect=[{"plan": "free"}, {**project, field: value}],
                ),
                self.assertRaises(ValueError),
            ):
                supabase.check_project("llm-chat")
        with (
            patch.object(supabase, "api", return_value={"plan": "pro"}),
            self.assertRaises(ValueError),
        ):
            supabase.check_project("llm-chat")

    def test_protected_verification_only_runs_plan_commands_with_selected_secret(self):
        env = {
            "SUPABASE_LLM_CHAT_DB_PASSWORD": "production-fixture",
            "SUPABASE_BACKSTAGE_DB_PASSWORD": "sandbox-fixture",
        }
        with (
            patch.dict(supabase.os.environ, env, clear=True),
            patch.object(supabase, "check_project"),
            patch.object(
                supabase.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(
                    [], 0, stdout=json.dumps(plan_for("llm-chat", PRODUCTION_REF))
                ),
            ) as run,
            patch("builtins.print"),
        ):
            supabase.execute(UNITS["production"])
        self.assertEqual(
            [call.args[0][1] for call in run.call_args_list],
            ["init", "validate", "plan", "show"],
        )
        for call in run.call_args_list:
            self.assertEqual(
                call.kwargs["env"], {"TF_VAR_database_password": "production-fixture"}
            )

    def test_rejects_swapped_registry_metadata_before_infrastructure_access(self):
        for key, value in (
            ("environment", "sandbox"),
            ("path", UNITS["sandbox"]["path"]),
            ("var_file", UNITS["sandbox"]["var_file"]),
        ):
            with (
                self.subTest(key=key),
                patch.object(supabase, "check_project") as check_project,
            ):
                with self.assertRaises(ValueError):
                    supabase.execute({**UNITS["production"], key: value})
                check_project.assert_not_called()
