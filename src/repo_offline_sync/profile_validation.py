"""Static validation for host profiles targeting Ubuntu."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any

from repo_offline_sync.core import SyncError

DEPLOY_PHASES = ("preflight", "build", "pre_activate", "post_activate", "health")
ACTION_PHASES = (*DEPLOY_PHASES, "post_rollback")
FAILURE_POLICIES = ("rollback", "keep-failed-stopped")
ACTION_CONTEXT_PREFIX = "ROS_SYNC_"
_PROTECTED_ROOTS = tuple(PurePosixPath(path) for path in (
    "/proc", "/sys", "/dev", "/run", "/var/lib/repo-offline-sync",
))
_SHELLS = {"sh", "bash", "dash", "ash", "ksh", "mksh", "zsh", "fish", "csh", "tcsh"}
_WINDOWS_DEVICE = re.compile(r"CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]", re.IGNORECASE)


def is_posix_user(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", value) is not None


def is_pairing_token(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def is_portable_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value) is not None
        and not value.endswith(".")
        and _WINDOWS_DEVICE.fullmatch(value.split(".", 1)[0]) is None
    )


def _path_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and "\\" not in value and all(ord(ch) >= 32 for ch in value)


def destination_risk(value: Any, service_user: str) -> bool:
    """Validate target path structure and report whether it needs acknowledgement."""
    if not _path_string(value) or not value.startswith("/") or value.startswith("//"):
        raise SyncError("destination 必须是 Ubuntu 的绝对 POSIX 路径，例如 /home/ubuntu/offline-app", 2)
    path = PurePosixPath(value)
    if path == PurePosixPath("/") or ".." in path.parts:
        raise SyncError("destination 不能是根目录或包含 '..' 路径段", 2)
    if any(path.is_relative_to(root) or root.is_relative_to(path) for root in _PROTECTED_ROOTS):
        raise SyncError("destination 不能与系统运行目录或更新器状态目录重叠", 2)
    home = PurePosixPath("/home") / service_user
    if path == home:
        raise SyncError("destination 必须是服务用户主目录下的子路径，或另一个可部署路径", 2)
    return not path.is_relative_to(home) or any(part in {".ssh", ".gnupg"} for part in path.parts)


def _relative_path(value: Any, *, allow_current: bool = False) -> bool:
    if not _path_string(value):
        return False
    path = PurePosixPath(value)
    return (
        not path.is_absolute()
        and not re.match(r"^[A-Za-z]:", value)
        and ".." not in path.parts
        and (allow_current or bool(path.parts))
    )


def _persistent_errors(items: Any) -> list[str]:
    if not isinstance(items, list):
        return ["persistent_paths 必须是相对路径数组"]
    errors: list[str] = []
    seen: set[PurePosixPath] = set()
    for index, item in enumerate(items):
        field = f"persistent_paths[{index}]"
        if not _relative_path(item):
            errors.append(f"{field} 必须是非空相对 POSIX 路径，且不能包含 '..'")
            continue
        path = PurePosixPath(item)
        if ".git" in path.parts or path.parts[0] == ".repo-offline-sync-ready":
            errors.append(f"{field} 不能指向 Git 元数据或更新器标记文件")
        if any(path.is_relative_to(other) or other.is_relative_to(path) for other in seen):
            errors.append(f"{field} 与本清单中的另一条路径重复或嵌套")
        seen.add(path)
    return errors


def _action_errors(item: Any, field: str) -> list[str]:
    if not isinstance(item, dict):
        return [f"{field} 必须是对象"]
    errors: list[str] = []
    argv = item.get("argv")
    if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) and "\x00" not in arg for arg in argv) or not argv[0].strip():
        errors.append(f"{field}.argv 必须是非空字符串数组，首项必须是可执行命令")
    elif PurePosixPath(argv[0]).name in _SHELLS and any(
        arg == "--command" or arg.startswith("--command=") or re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", arg)
        for arg in argv[1:]
    ):
        errors.append(f"{field}.argv 禁止 shell -c、-lc 等命令字符串，请传递独立的命令参数")
    name = item.get("name", "action")
    if not isinstance(name, str) or not name.strip() or any(ord(ch) < 32 for ch in name):
        errors.append(f"{field}.name 必须是非空名称")
    if not _relative_path(item.get("cwd", "."), allow_current=True):
        errors.append(f"{field}.cwd 必须是 '.' 或发布目录内的相对 POSIX 路径")
    if "user" in item and not is_posix_user(item["user"]):
        errors.append(f"{field}.user 必须是有效的 Ubuntu 用户名")
    timeout = item.get("timeout", 300)
    if type(timeout) is not int or timeout <= 0:
        errors.append(f"{field}.timeout 必须是大于 0 的整数秒数")
    env = item.get("env", {})
    if not isinstance(env, dict) or any(
        not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
        or not isinstance(value, str) or "\x00" in value
        for key, value in env.items()
    ):
        errors.append(f"{field}.env 必须是环境变量名到字符串值的对象")
    return errors


def profile_errors(profile: dict[str, Any]) -> list[str]:
    """Return all detectable field errors without accessing the target filesystem."""
    errors: list[str] = []
    if profile.get("schema") != "host-profile-v1":
        errors.append("schema 必须为 host-profile-v1")
    identity = profile.get("identity")
    if not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{64}", identity):
        errors.append("identity 必须是 64 位小写十六进制字符")
    for field in ("common_git_dir", "remote"):
        value = profile.get(field)
        if not isinstance(value, str) or not value.strip() or "\x00" in value:
            errors.append(f"{field} 必须是非空字符串")
    for field in ("repo_id", "target_id"):
        if not is_portable_id(profile.get(field)):
            errors.append(f"{field} 必须是可作为文件名的标识符，由字母、数字、点、下划线或连字符组成")
    if not is_pairing_token(profile.get("pairing_token")):
        errors.append("pairing_token 必须是 32 位小写十六进制字符")
    user = profile.get("service_user")
    if not is_posix_user(user):
        errors.append("service_user 必须是有效的 Ubuntu 用户名")
    try:
        destination_risk(profile.get("destination"), user if is_posix_user(user) else "root")
    except SyncError as exc:
        errors.append(str(exc))
    unit = profile.get("service_unit", "")
    if not isinstance(unit, str) or (unit and not re.fullmatch(r"[A-Za-z0-9_.@:]([A-Za-z0-9_.@:-]|\\x[0-9a-fA-F]{2})*\.[A-Za-z]+", unit)):
        errors.append("service_unit 必须为空或是有效的 systemd 单元名，例如 app.service")
    if profile.get("failure_policy", "rollback") not in FAILURE_POLICIES:
        errors.append("failure_policy 必须为 rollback 或 keep-failed-stopped")
    if not isinstance(profile.get("danger_enabled", False), bool):
        errors.append("danger_enabled 必须是布尔值")
    generation = profile.get("generation", 0)
    if type(generation) is not int or generation < 0:
        errors.append("generation 必须是非负整数")
    errors.extend(_persistent_errors(profile.get("persistent_paths", [])))
    actions = profile.get("actions", {})
    if not isinstance(actions, dict):
        return [*errors, "actions 必须是按阶段分组的对象"]
    for phase, items in actions.items():
        if phase not in ACTION_PHASES:
            errors.append(f"actions 包含未知阶段 {phase!r}")
        elif not isinstance(items, list):
            errors.append(f"actions.{phase} 必须是数组")
        else:
            for index, item in enumerate(items):
                errors.extend(_action_errors(item, f"actions.{phase}[{index}]"))
    return errors


def require_valid_profile(profile: dict[str, Any]) -> None:
    errors = profile_errors(profile)
    if errors:
        raise SyncError("Profile 校验失败\n" + "\n".join(f"  - {error}" for error in errors), 2)


def action_context_overrides(profile: dict[str, Any]) -> list[str]:
    """Identify explicit action environment entries in the updater's namespace."""
    return [
        f"actions.{phase}[{index}].env.{key}"
        for phase, items in profile.get("actions", {}).items()
        for index, item in enumerate(items)
        for key in item.get("env", {})
        if key.startswith(ACTION_CONTEXT_PREFIX)
    ]


def normalized_actions(profile: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Fill action defaults after static validation."""
    raw = profile.get("actions", {})
    return {
        phase: [
            {
                "name": item.get("name", f"{phase}-{index}"),
                "argv": item["argv"],
                "cwd": item.get("cwd", "."),
                "env": item.get("env", {}),
                "user": item.get("user", profile["service_user"]),
                "timeout": item.get("timeout", 300),
            }
            for index, item in enumerate(raw.get(phase, []), 1)
        ]
        for phase in ACTION_PHASES
    }
