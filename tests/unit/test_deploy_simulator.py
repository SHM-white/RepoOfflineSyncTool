import json
import unittest
from copy import deepcopy
from typing import Any

from repo_offline_sync.deploy_simulator import (
    format_simulation_report,
    simulate_deployment,
)


def _profile(**overrides: Any) -> dict[str, Any]:
    return {
        "schema": "host-profile-v1",
        "identity": "a" * 64,
        "common_git_dir": "/repos/app/.git",
        "remote": "origin",
        "repo_id": "app",
        "target_id": "ubuntu-test",
        "pairing_token": "b" * 32,
        "service_user": "ubuntu",
        "destination": "/home/ubuntu/offline-app",
        "service_unit": "app.service",
        "failure_policy": "rollback",
        "persistent_paths": ["data/state"],
        "actions": {
            "health": [{"name": "check-health", "argv": ["./health"]}],
            "post_activate": [{"name": "verify", "argv": ["./verify"], "timeout": 40}],
            "pre_activate": [{"name": "prepare", "argv": ["./prepare"], "timeout": 30}],
            "build": [{"name": "compile", "argv": ["./build"], "timeout": 20}],
            "preflight": [{"name": "check-config", "argv": ["./check"], "timeout": 10}],
            "post_rollback": [{"name": "recover", "argv": ["./recover"], "timeout": 60}],
        },
        **overrides,
    }


class DeploySimulatorTests(unittest.TestCase):
    def test_valid_profile_orders_steps_and_sums_action_timeouts(self) -> None:
        profile = _profile()
        original = deepcopy(profile)

        report = simulate_deployment(profile)

        self.assertTrue(report.ok)
        self.assertEqual(profile, original)
        self.assertEqual(report.destination, "/home/ubuntu/offline-app")
        self.assertEqual(report.errors, ())
        self.assertEqual(report.warnings, ())
        self.assertEqual(report.rollback_steps, ())
        self.assertEqual(report.total_timeout_budget_s, 400)
        self.assertEqual([step.order for step in report.steps], list(range(1, 11)))
        self.assertEqual(
            [step.phase for step in report.steps],
            [
                "preflight", "build", "pre_activate", "pre_stop", "swap_release",
                "preserve_persistent", "service_restart", "post_activate", "health",
                "post_deploy",
            ],
        )

    def test_failure_restores_previous_release_and_runs_rollback_actions(self) -> None:
        report = simulate_deployment(_profile(), fail_action="verify")

        self.assertFalse(report.ok)
        self.assertIn("verify", report.errors[0])
        self.assertEqual(report.steps[-1].name, "verify")
        self.assertTrue(report.steps[-1].rollback_triggered)
        self.assertEqual(
            [(step.phase, step.name) for step in report.rollback_steps],
            [("rollback", "restore_previous_release"), ("post_rollback", "recover")],
        )
        self.assertEqual([step.order for step in report.rollback_steps], [9, 10])
        self.assertEqual(report.total_timeout_budget_s, 160)

    def test_non_rollback_policies_skip_restore_and_warn(self) -> None:
        for policy in ("keep", "manual", "keep-failed-stopped"):
            with self.subTest(policy=policy):
                report = simulate_deployment(_profile(failure_policy=policy), fail_phase="swap_release")

                self.assertFalse(report.ok)
                self.assertEqual(report.failure_policy, policy)
                self.assertEqual(report.steps[-1].phase, "swap_release")
                self.assertFalse(report.steps[-1].rollback_triggered)
                self.assertEqual(report.rollback_steps, ())
                self.assertTrue(any("回滚" in warning and policy in warning for warning in report.warnings))

    def test_action_name_can_be_scoped_to_a_phase(self) -> None:
        report = simulate_deployment(
            _profile(actions={
                "preflight": [{"name": "check", "argv": ["./check"]}],
                "health": [{"name": "check", "argv": ["./check"]}],
            }),
            fail_phase="health",
            fail_action="check",
        )

        self.assertFalse(report.ok)
        self.assertEqual(report.steps[-1].phase, "health")
        self.assertFalse(report.steps[0].rollback_triggered)

    def test_unknown_failure_step_is_reported(self) -> None:
        report = simulate_deployment(_profile(), fail_action="missing")

        self.assertFalse(report.ok)
        self.assertIn("missing", report.errors[0])
        self.assertEqual(report.rollback_steps, ())

    def test_high_risk_destination_requires_acknowledgment(self) -> None:
        profile = _profile(destination="/srv/offline-app")
        rejected = simulate_deployment(profile)
        acknowledged = simulate_deployment({**profile, "danger_enabled": True})

        self.assertFalse(rejected.ok)
        self.assertTrue(any("destination" in error for error in rejected.errors))
        self.assertEqual(rejected.steps, ())
        self.assertTrue(acknowledged.ok)
        self.assertTrue(any("高风险" in warning for warning in acknowledged.warnings))

    def test_invalid_persistent_paths_are_reported(self) -> None:
        for paths in (["data/../other"], ["/var/data"], ["data", "./data/"], ["data/state", "data"]):
            with self.subTest(paths=paths):
                report = simulate_deployment(_profile(persistent_paths=paths))

                self.assertFalse(report.ok)
                self.assertTrue(any("persistent_paths" in error for error in report.errors))
                self.assertEqual(report.steps, ())

    def test_invalid_profile_fields_are_reported(self) -> None:
        report = simulate_deployment(_profile(identity="invalid", actions={"typo": []}))

        self.assertFalse(report.ok)
        self.assertTrue(any("identity" in error for error in report.errors))
        self.assertTrue(any("typo" in error for error in report.errors))
        self.assertEqual(report.steps, ())

    def test_manifest_can_contain_deployment_fields_or_a_profile(self) -> None:
        flat_manifest = {
            "schema": "manifest-v1",
            "service_user": "ubuntu",
            "destination": "/home/ubuntu/offline-app",
            "actions": {"build": [{"argv": ["./build"], "timeout": 45}]},
        }
        embedded_manifest = {"schema": "manifest-v1", "profile": _profile()}

        flat_report = simulate_deployment(flat_manifest)
        self.assertTrue(flat_report.ok)
        self.assertEqual(flat_report.steps[0].name, "build-1")
        self.assertEqual(flat_report.total_timeout_budget_s, 45)
        self.assertEqual(simulate_deployment(embedded_manifest), simulate_deployment(_profile()))

    def test_timeout_warning_accounts_for_rollback_actions(self) -> None:
        profile = _profile(actions={
            "health": [{"argv": ["./health"], "timeout": 900}],
            "post_rollback": [{"argv": ["./recover"], "timeout": 1}],
        })

        clean_report = simulate_deployment(profile)
        self.assertEqual(clean_report.total_timeout_budget_s, 900)
        self.assertEqual(clean_report.warnings, ())

        failed_report = simulate_deployment(profile, fail_phase="health")
        self.assertEqual(failed_report.total_timeout_budget_s, 901)
        self.assertTrue(any("超过 900 秒" in warning for warning in failed_report.warnings))

    def test_report_serializes_to_json_and_formats_chinese_summary(self) -> None:
        report = simulate_deployment(_profile(), fail_phase="service_restart")
        data = report.to_dict()

        self.assertEqual(json.loads(json.dumps(data)), data)
        self.assertFalse(data["ok"])
        self.assertTrue(data["steps"][-1]["rollback_triggered"])
        self.assertEqual(data["rollback_steps"][0]["name"], "restore_previous_release")

        summary = format_simulation_report(report)
        self.assertIn("部署模拟失败", summary)
        self.assertIn(report.destination, summary)
        self.assertIn(f"超时预算 {report.total_timeout_budget_s} 秒", summary)
        self.assertIn("触发回滚", summary)
        self.assertIn("恢复上一版本", summary)
        self.assertIn("部署模拟成功", format_simulation_report(simulate_deployment(_profile())))


if __name__ == "__main__":
    unittest.main()
