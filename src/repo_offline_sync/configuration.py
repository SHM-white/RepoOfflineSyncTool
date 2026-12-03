"""Lightweight XDG host profiles and target configuration."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import uuid
from pathlib import Path
from typing import Any

from repo_offline_sync.core import SyncError, atomic_json, load_json
from repo_offline_sync.profile_validation import ACTION_PHASES, is_pairing_token, is_portable_id, is_posix_user

APP = "repo-offline-sync"
TARGET_STATE_DIRS = ("repos", "releases", "persistent", "staging", "transactions", "results", "pending-results", "backups")


def _xdg(name: str, fallback: Path) -> Path:
    return Path(os.environ.get(name, str(fallback))).expanduser() / APP


def config_root() -> Path:
    return _xdg("XDG_CONFIG_HOME", Path.home() / ".config")


def cache_root() -> Path:
    return _xdg("XDG_CACHE_HOME", Path.home() / ".cache")


def state_root() -> Path:
    return _xdg("XDG_STATE_HOME", Path.home() / ".local/state")


def target_state_root() -> Path:
    return Path(os.environ.get("REPO_OFFLINE_SYNC_STATE", "/var/lib/repo-offline-sync"))


def target_config_path() -> Path:
    return Path(os.environ.get("REPO_OFFLINE_SYNC_TARGET_CONFIG", "/etc/repo-offline-sync/target.json"))


def pairing_token() -> str:
    return secrets.token_hex(16)


def repository_identity(common_git_dir: Path, remote: str) -> str:
    raw = f"{common_git_dir.resolve()}\0{remote}".encode()
    return hashlib.sha256(raw).hexdigest()


def profile_path(identity: str) -> Path:
    return config_root() / "repos" / f"{identity}.json"


def default_profile(identity: str, common_git_dir: Path, remote: str) -> dict[str, Any]:
    service_user = os.environ.get("USER", "") if os.name != "nt" else ""
    if not is_posix_user(service_user):
        service_user = "ubuntu" if os.name == "nt" else "root"
    return {
        "schema": "host-profile-v1",
        "identity": identity,
        "repo_id": uuid.uuid4().hex,
        "common_git_dir": str(common_git_dir.resolve()),
        "remote": remote,
        "target_id": "default",
        "pairing_token": pairing_token(),
        "destination": f"/home/{service_user}/offline-app",
        "service_user": service_user,
        "service_unit": "",
        "persistent_paths": [],
        "failure_policy": "rollback",
        "danger_enabled": False,
        "generation": 0,
        "actions": {phase: [] for phase in ACTION_PHASES},
    }


def read_profile(path: Path) -> dict[str, Any] | None:
    """Read a host profile without creating it."""
    try:
        value = load_json(path)
    except FileNotFoundError:
        return None
    except json.JSONDecodeError as exc:
        raise SyncError(f"Profile JSON 格式错误（第 {exc.lineno} 行，第 {exc.colno} 列）：{path}", 2) from exc
    except UnicodeError as exc:
        raise SyncError(f"无法解码 Profile JSON：{path}", 2) from exc
    if not isinstance(value, dict):
        raise SyncError(f"Profile JSON 顶层必须是对象：{path}", 2)
    return value


def load_or_create_profile(common_git_dir: Path, remote: str) -> tuple[Path, dict[str, Any], bool]:
    identity = repository_identity(common_git_dir, remote)
    path = profile_path(identity)
    value = read_profile(path)
    if value is not None:
        return path, value, False
    value = default_profile(identity, common_git_dir, remote)
    atomic_json(path, value)
    return path, value, True


def save_profile(path: Path, profile: dict[str, Any]) -> None:
    atomic_json(path, profile)


def create_target_config(path: Path | None = None) -> dict[str, Any]:
    value = {
        "schema": "target-v1",
        "target_id": uuid.uuid4().hex,
        "pairing_token": pairing_token(),
    }
    atomic_json(path or target_config_path(), value)
    return value


def load_target_config(path: Path | None = None) -> dict[str, Any]:
    config = path or target_config_path()
    if not config.exists():
        raise SyncError(f"target is not configured: {config}", 2)
    try:
        value = load_json(config)
    except ValueError as exc:
        raise SyncError(f"invalid target config JSON: {config}", 2) from exc
    if not isinstance(value, dict) or value.get("schema") != "target-v1":
        raise SyncError(f"invalid target config: {config}", 2)
    return value


def pairing_fields(value: Any) -> dict[str, str]:
    """Validate and extract only the fields shared with the packaging host."""
    if not isinstance(value, dict):
        raise SyncError("配对 JSON 顶层必须是对象", 2)
    target_id, token = value.get("target_id"), value.get("pairing_token")
    if not is_portable_id(target_id):
        raise SyncError("target_id 缺失或不是有效的目标标识符", 2)
    if not is_pairing_token(token):
        raise SyncError("pairing_token 必须是 32 位小写十六进制字符", 2)
    return {"target_id": target_id, "pairing_token": token}


def pairing_document(config: dict[str, Any]) -> dict[str, str]:
    """Build the portable pairing JSON without other target settings."""
    return {"schema": "target-v1", **pairing_fields(config)}


def pairing_command(config: dict[str, Any]) -> str:
    fields = pairing_fields(config)
    return (
        "python3 -m repo_offline_sync.cli profile set . "
        f"--target-id {fields['target_id']} --pairing-token {fields['pairing_token']}"
    )
