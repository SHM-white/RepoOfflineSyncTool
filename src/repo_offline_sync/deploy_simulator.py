"""Simulate Ubuntu deployment and rollback plans from configuration alone."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from typing import Any

from repo_offline_sync.core import SyncError
from repo_offline_sync.profile_validation import (
    DEPLOY_PHASES,
    destination_risk,
    is_posix_user,
    normalized_actions,
    profile_errors,
)

_PROFILE_METADATA = (
    "identity", "common_git_dir", "remote", "repo_id", "target_id", "pairing_token",
)
_TIMEOUT_WARNING_S = 900


@dataclass(frozen=True)
class SimulatedStep:
    order: int
    phase: str
    kind: str
    name: str
    timeout_s: int
    rollback_triggered: bool
    detail: str


@dataclass(frozen=True)
class DeploySimulationReport:
    ok: bool
    destination: str
    failure_policy: str
    total_timeout_budget_s: int
    errors: tuple[str, ...]
    warnings: tuple[str, ...]
    steps: tuple[SimulatedStep, ...]
    rollback_steps: tuple[SimulatedStep, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "destination": self.destination,
            "failure_policy": self.failure_policy,
            "total_timeout_budget_s": self.total_timeout_budget_s,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "steps": [asdict(step) for step in self.steps],
            "rollback_steps": [asdict(step) for step in self.rollback_steps],
        }


def _validation_errors(profile: dict[str, Any], *, manifest: bool) -> list[str]:
    validation_profile = profile.copy()
    if manifest:
        validation_profile["schema"] = "host-profile-v1"
    if profile.get("failure_policy") in ("keep", "manual"):
        validation_profile["failure_policy"] = "keep-failed-stopped"

    errors = profile_errors(validation_profile)
    if manifest:
        # A manifest can omit host registration fields. Check any it supplies.
        missing_fields = tuple(f"{field} " for field in _PROFILE_METADATA if field not in profile)
        errors = [error for error in errors if not error.startswith(missing_fields)]
    return errors


def _action_steps(
    phase: str, actions: list[dict[str, Any]], start_order: int,
) -> list[SimulatedStep]:
    return [
        SimulatedStep(
            order, phase, "action", action["name"], action["timeout"], False,
            f"工作目录 {action['cwd']}，用户 {action['user']}",
        )
        for order, action in enumerate(actions, start_order)
    ]


def _forward_steps(
    profile: dict[str, Any], actions: dict[str, list[dict[str, Any]]],
) -> list[SimulatedStep]:
    steps: list[SimulatedStep] = []
    service_unit = profile.get("service_unit", "")

    def add_operation(phase: str, kind: str, name: str, detail: str) -> None:
        steps.append(SimulatedStep(len(steps) + 1, phase, kind, name, 0, False, detail))

    for phase in DEPLOY_PHASES:
        if phase == "post_activate":
            if service_unit:
                add_operation("pre_stop", "service", service_unit, "停止服务")
            add_operation("swap_release", "release", "swap_release", "切换到新版本")
            for path in profile.get("persistent_paths", []):
                add_operation("preserve_persistent", "persistent_path", path, "保留持久化路径")
            if service_unit:
                add_operation("service_restart", "service", service_unit, "重启服务")
        steps.extend(_action_steps(phase, actions[phase], len(steps) + 1))
    add_operation("post_deploy", "deployment", "complete_deployment", "完成部署")
    return steps


def simulate_deployment(
    profile: dict[str, Any], *, fail_phase: str | None = None, fail_action: str | None = None,
) -> DeploySimulationReport:
    """Plan deployment without side effects, optionally failing the first matching step.

    When both selectors are set, the phase limits the action name search. The
    timeout budget covers the forward steps reached and any planned rollback.
    """
    manifest = isinstance(profile, dict) and profile.get("schema") == "manifest-v1"
    settings = profile.get("profile", profile) if manifest else profile
    if not isinstance(settings, dict):
        field = "manifest-v1 的 profile" if manifest else "profile"
        return DeploySimulationReport(False, "", "", 0, (f"{field} 必须是对象",), (), (), ())

    errors = _validation_errors(settings, manifest=manifest)
    warnings: list[str] = []
    destination = settings.get("destination")
    policy = settings.get("failure_policy", "rollback")
    service_user = settings.get("service_user")
    if is_posix_user(service_user):
        try:
            high_risk = destination_risk(destination, service_user)
        except SyncError:
            # profile_errors already reports structural destination errors.
            high_risk = False
        if high_risk:
            if settings.get("danger_enabled") is True:
                warnings.append("destination 属于高风险路径，已通过 danger_enabled 确认")
            else:
                errors.append("destination 属于高风险路径，需要显式设置 danger_enabled")

    steps: list[SimulatedStep] = []
    rollback_steps: list[SimulatedStep] = []
    if not errors:
        actions = normalized_actions(settings)
        steps = _forward_steps(settings, actions)
        if fail_phase is not None or fail_action is not None:
            failed_step = next(
                (step for step in steps
                 if (fail_phase is None or step.phase == fail_phase)
                 and (fail_action is None or (step.kind == "action" and step.name == fail_action))),
                None,
            )
            if failed_step is None:
                errors.append(f"找不到模拟失败步骤（fail_phase={fail_phase!r}，fail_action={fail_action!r}）")
                steps = []
            else:
                errors.append(f"模拟失败 [{failed_step.phase}] {failed_step.name}")
                steps = steps[:failed_step.order]
                if policy == "rollback":
                    steps[-1] = replace(failed_step, rollback_triggered=True)
                    rollback_steps.append(SimulatedStep(
                        len(steps) + 1, "rollback", "release", "restore_previous_release",
                        0, False, "恢复上一版本",
                    ))
                    rollback_steps.extend(_action_steps(
                        "post_rollback", actions["post_rollback"], len(steps) + 2,
                    ))
                else:
                    warnings.append(f"失败策略 {policy} 已跳过自动回滚")

    budget = sum(step.timeout_s for step in (*steps, *rollback_steps))
    if budget > _TIMEOUT_WARNING_S:
        warnings.append(f"总超时预算 {budget} 秒超过 {_TIMEOUT_WARNING_S} 秒")

    return DeploySimulationReport(
        ok=not errors,
        destination=destination if isinstance(destination, str) else "",
        failure_policy=policy if isinstance(policy, str) else "",
        total_timeout_budget_s=budget,
        errors=tuple(errors),
        warnings=tuple(warnings),
        steps=tuple(steps),
        rollback_steps=tuple(rollback_steps),
    )


def format_simulation_report(report: DeploySimulationReport) -> str:
    status = "成功" if report.ok else "失败"
    lines = [
        f"部署模拟{status} | 目标 {report.destination or '未指定'}"
        f" | 失败策略 {report.failure_policy or '未指定'}"
        f" | 超时预算 {report.total_timeout_budget_s} 秒",
    ]
    for heading, steps in (("部署步骤", report.steps), ("回滚步骤", report.rollback_steps)):
        if steps:
            lines.append(heading)
            for step in steps:
                triggered = "（触发回滚）" if step.rollback_triggered else ""
                timeout = f"（{step.timeout_s} 秒）" if step.timeout_s else ""
                lines.append(f"  {step.order}. [{step.phase}] {step.name}{timeout} {step.detail}{triggered}")
    lines.extend(f"错误  {error}" for error in report.errors)
    lines.extend(f"警告  {warning}" for warning in report.warnings)
    return "\n".join(lines)
