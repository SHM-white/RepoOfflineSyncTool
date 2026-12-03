"""Small host-profile maintenance utility."""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any

from repo_offline_sync.configuration import (
    default_profile, load_or_create_profile, pairing_fields, profile_path, read_profile, repository_identity, save_profile,
)
from repo_offline_sync.core import SyncError, load_json
from repo_offline_sync.gitrepo import repository_facts, repository_source
from repo_offline_sync.profile_validation import (
    ACTION_PHASES,
    DEPLOY_PHASES,
    action_context_overrides,
    destination_risk,
    is_pairing_token,
    normalized_actions,
    require_valid_profile,
)

TEMPLATES = ("generic", "cmake-systemd", "python-service")
EDITABLE_FIELDS = (
    "target_id", "pairing_token", "destination", "service_user", "service_unit",
    "failure_policy", "persistent_paths", "danger_enabled",
)


def prompt(label: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    return input(f"{label}{suffix}：").strip() or default


def choose(label: str, options: list[tuple[str, str]], *, default: int = 1) -> str:
    print(label)
    for index, (_, description) in enumerate(options, 1):
        marker = "（默认）" if index == default else ""
        print(f"  {index}. {description}{marker}")
    while True:
        raw = prompt("请选择", str(default))
        try:
            index = int(raw)
        except ValueError:
            index = 0
        if 1 <= index <= len(options):
            return options[index - 1][0]
        print(f"请输入 1～{len(options)} 之间的数字。")


def configure_profile(profile: dict[str, Any]) -> None:
    """Collect deployment settings for a new profile."""
    print("请从目标机安装程序输出中复制目标 ID 和配对令牌。")
    profile["target_id"] = prompt("目标 ID", profile["target_id"])
    token = prompt("配对令牌（留空则使用自动生成值）") or profile["pairing_token"]
    if not is_pairing_token(token):
        raise SyncError("配对令牌必须是 32 位小写十六进制字符", 2)
    profile["pairing_token"] = token
    profile["service_user"] = prompt("运行服务的 Ubuntu 用户", profile["service_user"])
    profile["destination"] = prompt("目标机部署路径", f"/home/{profile['service_user']}/offline-app")
    profile["service_unit"] = prompt("systemd 服务单元名称（可留空）")
    persistent = prompt("跨版本保留的相对路径（用英文逗号分隔，可留空）")
    profile["persistent_paths"] = [part.strip() for part in persistent.split(",") if part.strip()]
    profile["failure_policy"] = choose(
        "新版本部署失败时如何处理？",
        [("rollback", "自动回滚到上一个可用版本"), ("keep-failed-stopped", "保留失败版本并停止服务")],
    )


def apply_template(profile: dict[str, Any], template: str) -> None:
    """Set initial actions using the draft's deployment settings."""
    actions = profile["actions"]
    if template == "cmake-systemd":
        actions["build"] = [
            {"name": "cmake-configure", "argv": ["cmake", "-S", ".", "-B", "build"]},
            {"name": "cmake-build", "argv": ["cmake", "--build", "build", "--parallel", "2"], "timeout": 1200},
        ]
    elif template == "python-service":
        actions["preflight"] = [{"name": "python-version", "argv": ["python3", "--version"]}]
        actions["build"] = [{"name": "python-compile", "argv": ["python3", "-m", "compileall", "-q", "."]}]
    if template != "generic" and profile["service_unit"]:
        actions["health"] = [{"name": "service-health", "argv": ["systemctl", "is-active", "--quiet", profile["service_unit"]]}]


def init_profile(repo: Path, template: str | None, *, non_interactive: bool) -> None:
    _, common, remote = repository_source(repo)
    identity = repository_identity(common, remote)
    path = profile_path(identity)
    if read_profile(path) is not None:
        print(f"此仓库已有 Profile：{path}")
        return
    profile = default_profile(identity, common, remote)
    if not non_interactive:
        if template is None:
            template = choose("选择 Profile 模板", [(name, name) for name in TEMPLATES])
        configure_profile(profile)
    template = template or "generic"
    apply_template(profile, template)
    require_valid_profile(profile)
    save_profile(path, profile)
    print(f"已创建 Profile（{template}）：{path}")
    print("部署前请核对目标 ID、配对令牌、Ubuntu 用户和部署路径。")


def existing_profile(repo: Path) -> tuple[Path, dict[str, Any]]:
    _, common, remote = repository_source(repo)
    path = profile_path(repository_identity(common, remote))
    profile = read_profile(path)
    if profile is None:
        raise SyncError(f"找不到 Profile：{path}。请先运行 profile init。", 2)
    return path, profile


def print_actions(actions: dict[str, list[dict[str, Any]]], *, show_rollback: bool = True) -> None:
    phases = ACTION_PHASES if show_rollback or actions["post_rollback"] else DEPLOY_PHASES
    for phase in phases:
        print(f"  {phase}（{len(actions[phase])} 项）")
        for index, item in enumerate(actions[phase], 1):
            argv = json.dumps(item["argv"], ensure_ascii=False)
            print(f"    {index}. {item['name']} [{item['user']}, cwd={item['cwd']}, {item['timeout']} 秒] {argv}")


def show_profile(path: Path, profile: dict[str, Any]) -> None:
    print(f"Profile：{path}")
    print(f"  仓库 ID：{profile['repo_id']} · 目标 ID：{profile['target_id']} · 已发布代次：{profile.get('generation', 0)}")
    print(f"  部署路径：{profile['destination']}")
    print(f"  服务用户：{profile['service_user']} · 服务单元：{profile.get('service_unit') or '未配置'}")
    print(f"  失败策略：{profile.get('failure_policy', 'rollback')}")
    print(f"  高风险路径标记：{'已启用' if profile.get('danger_enabled', False) else '未启用'}")
    paths = profile.get("persistent_paths", [])
    print(f"  保留路径：{', '.join(paths) if paths else '无'}")
    print_actions(normalized_actions(profile), show_rollback=False)


def validate_profile(path: Path, profile: dict[str, Any]) -> None:
    require_valid_profile(profile)
    _show_validation(path, profile)


def _show_validation(path: Path, profile: dict[str, Any]) -> None:
    print(f"Profile 校验通过：{path}")
    if destination_risk(profile["destination"], profile["service_user"]):
        print("警告：此部署路径属于高风险路径，发布时需要人工确认。")
    for field in action_context_overrides(profile):
        print(f"提示：{field} 由动作显式设置，优先于同名的默认上下文值。")


def set_profile(path: Path, profile: dict[str, Any], settings: dict[str, Any]) -> None:
    """Validate and save editable fields for an existing profile."""
    if not settings:
        raise SyncError("profile set 至少需要一个设置选项", 2)
    if settings.keys() - set(EDITABLE_FIELDS):
        raise SyncError("profile set 包含不可编辑字段", 2)
    updated = profile | settings
    require_valid_profile(updated)
    save_profile(path, updated)
    print(f"已更新字段：{', '.join(settings)}")
    _show_validation(path, updated)
    if any(key in settings and settings[key] != profile.get(key) for key in ("target_id", "pairing_token")):
        print("生成新包前，请核对目标机配置中的目标 ID 和配对令牌。")


def load_pairing_json(path: Path) -> dict[str, str]:
    try:
        value = load_json(path.expanduser())
    except (OSError, RuntimeError, ValueError) as exc:
        raise SyncError(f"无法读取配对 JSON：{path}", 2) from exc
    try:
        return pairing_fields(value)
    except SyncError as exc:
        raise SyncError(f"配对 JSON 无效（{path}）：{exc}", 2) from exc


def add_action(path: Path, profile: dict[str, Any], phase: str, item: dict[str, Any]) -> None:
    require_valid_profile(profile)
    actions = profile.get("actions", {})
    updated = profile | {"actions": {**actions, phase: [*actions.get(phase, []), item]}}
    require_valid_profile(updated)
    save_profile(path, updated)
    print(f"已添加动作 {item['name']} 到 {phase}：{path}")


def remove_action(
    path: Path, profile: dict[str, Any], phase: str, *, name: str | None, index: int | None,
) -> None:
    if phase not in ACTION_PHASES or (name is None) == (index is None):
        raise SyncError("请指定一个有效阶段以及 --name 或 --index", 2)
    actions = profile.get("actions", {})
    items = actions.get(phase, []) if isinstance(actions, dict) else None
    if not isinstance(items, list):
        raise SyncError(f"actions.{phase} 必须是数组", 2)
    if name is not None:
        matches = [
            number for number, item in enumerate(items, 1)
            if isinstance(item, dict) and item.get("name", f"{phase}-{number}") == name
        ]
        if not matches:
            raise SyncError(f"{phase} 没有名为 {name!r} 的动作", 2)
        if len(matches) > 1:
            raise SyncError(f"{phase} 有多个名为 {name!r} 的动作，请用 --index 指定序号", 2)
        index = matches[0]
    if index is None or not 1 <= index <= len(items):
        raise SyncError(f"{phase} 中没有序号为 {index} 的动作（共 {len(items)} 项）", 2)
    remaining = items[:index - 1] + items[index:]
    updated = profile | {"actions": {**actions, phase: remaining}}
    require_valid_profile(updated)
    save_profile(path, updated)
    print(f"已删除 {phase} 阶段的第 {index} 项动作：{path}")


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in {"set", "remove-action"}:
        from repo_offline_sync.cli import main as cli_main

        return cli_main(["profile", *args])
    if not args or args[0] not in {"show", "edit", "rotate-token", "reset-settings"} or len(args) > 2:
        print("Usage: python3 -m repo_offline_sync.profile_tool {show|edit|rotate-token|reset-settings|set|remove-action} [repo]", file=sys.stderr)
        print("Run profile_tool set --help or profile_tool remove-action --help for options.", file=sys.stderr)
        return 2
    command = args[0]
    repo = Path(args[1]) if len(args) == 2 else Path.cwd()
    try:
        facts = repository_facts(repo)
        path, profile, _ = load_or_create_profile(facts["common_git_dir"], facts["remote"])
        if command == "show":
            print(path)
            print(f"repo_id={profile.get('repo_id')}")
            print(f"target_id={profile.get('target_id')}")
            print(f"destination={profile.get('destination')}")
            print(f"generation={profile.get('generation', 0)}")
            return 0
        if command == "edit":
            editor = os.environ.get("EDITOR", "vi")
            return subprocess.run([editor, str(path)], check=False).returncode
        if command == "rotate-token":
            token = secrets.token_hex(16)
            profile["pairing_token"] = token
            save_profile(path, profile)
            print(f"rotated pairing token in {path}")
            print(f"new_pairing_token={token}")
            print("Set the target config to the same token before using new packages.")
            return 0
        for key, value in {
            "service_unit": "",
            "persistent_paths": [],
            "failure_policy": "rollback",
            "danger_enabled": False,
            "actions": {phase: [] for phase in ACTION_PHASES},
        }.items():
            profile[key] = value
        save_profile(path, profile)
        print(f"reset editable execution settings in {path}")
        return 0
    except (SyncError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return getattr(exc, "exit_code", 8)


if __name__ == "__main__":
    raise SystemExit(main())
