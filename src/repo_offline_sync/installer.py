"""No-argument interactive target installer/repair/uninstall implementation."""

from __future__ import annotations

import os
import secrets
import shutil
import stat
import sys
from pathlib import Path
from typing import Any

from repo_offline_sync.configuration import (
    TARGET_STATE_DIRS, create_target_config, load_target_config, pairing_command, target_config_path, target_state_root,
)
from repo_offline_sync.core import SyncError, atomic_json, atomic_write, run

LIB = Path("/usr/lib/repo-offline-sync/repo_offline_sync")
LIBEXEC = Path("/usr/libexec/repo-offline-sync")
TARGET_COMMAND = Path("/usr/local/bin/repo-sync-target")
SYSTEMD = Path("/etc/systemd/system")
UDEV = Path("/etc/udev/rules.d")
TARGET_TOOLS = ("git", "lsblk", "findmnt", "mount", "umount", "systemctl", "udevadm")
SYSTEMD_UNITS = ("repo-offline-sync-boot.service", "repo-offline-sync-scan.service")
UDEV_RULE = "99-repo-offline-sync.rules"


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _require_root() -> None:
    if os.geteuid() != 0:
        raise SyncError("target installation requires root; run: sudo ./install_target.sh", 2)


def _wrapper(module: str, *, read_only: bool = False) -> str:
    flags = "-B -m" if read_only else "-m"
    return (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f"exec env PYTHONPATH=/usr/lib/repo-offline-sync /usr/bin/python3 {flags} repo_offline_sync.{module} \"$@\"\n"
    )


def _target_command_script() -> bytes:
    return f'#!/bin/sh\nexec "{LIBEXEC / "tui"}" "$@"\n'.encode("utf-8")


def _managed_target_command() -> bool:
    """Identify the installed wrapper or a link to the installed TUI."""
    try:
        info = TARGET_COMMAND.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode):
        link = TARGET_COMMAND.parent / os.readlink(TARGET_COMMAND)
        return Path(os.path.normpath(link)) == LIBEXEC / "tui"
    expected = _target_command_script()
    return (
        stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_size == len(expected)
        and TARGET_COMMAND.read_bytes() == expected
    )


def _copy_runtime() -> None:
    if os.path.lexists(TARGET_COMMAND) and not _managed_target_command():
        raise SyncError(f"无法安装目标机短命令，路径已由其他文件占用：{TARGET_COMMAND}", 2)
    source = _project_root() / "src" / "repo_offline_sync"
    shutil.rmtree(LIB, ignore_errors=True)
    LIB.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, LIB, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    LIBEXEC.mkdir(parents=True, exist_ok=True)
    for name, module in (
        ("scan", "scan_target"), ("status", "status"), ("doctor", "doctor_target"), ("tui", "tui_target"),
    ):
        script = _wrapper(module, read_only=name in {"doctor", "tui"})
        atomic_write(LIBEXEC / name, script.encode("utf-8"), mode=0o755)
    atomic_write(TARGET_COMMAND, _target_command_script(), mode=0o755)


def _copy_integration_assets() -> None:
    missing = [name for name in TARGET_TOOLS if shutil.which(name) is None]
    if missing:
        raise SyncError("missing required Ubuntu system tools: " + ", ".join(missing), 2)
    root = _project_root()
    for name in SYSTEMD_UNITS:
        shutil.copy2(root / "systemd" / name, SYSTEMD / name)
    shutil.copy2(root / "udev" / UDEV_RULE, UDEV / UDEV_RULE)
    run(["systemctl", "daemon-reload"])
    run(["udevadm", "control", "--reload-rules"], check=False)
    run(["systemctl", "enable", "repo-offline-sync-boot.service"])


def _ensure_state() -> None:
    root = target_state_root()
    for name in TARGET_STATE_DIRS:
        (root / name).mkdir(parents=True, exist_ok=True)
        os.chmod(root / name, 0o700)


def _show_credentials(config: dict[str, Any]) -> None:
    command = pairing_command(config)
    print("\nCopy these values into the packaging host profile:")
    print(f"target_id={config['target_id']}")
    print(f"pairing_token={config['pairing_token']}")
    print("On the packaging host, add the tool's src directory to PYTHONPATH and initialize the profile.")
    print("Then run this from the application repository:")
    print(command)
    print(f"Pairing JSON for --from-target-json: {target_config_path()}")
    print("The token is only a mismatch guard, not package authentication.\n")


def install_or_repair(*, regenerate: bool = False) -> None:
    _copy_runtime()
    _ensure_state()
    config_path = target_config_path()
    if regenerate or not config_path.exists():
        create_target_config(config_path)
    else:
        load_target_config(config_path)
    os.chmod(config_path, 0o600)
    _copy_integration_assets()
    run(["systemctl", "start", "repo-offline-sync-boot.service"], check=False)
    print("Repo Offline Sync target installed/repaired.")
    command = "sudo repo-sync-target"
    if sys.stdout.isatty() and os.environ.get("TERM") != "dumb":
        command = f"\x1b[1m{command}\x1b[0m"
    print(f"\n日常管理只需执行 {command}")
    print("首次配对：在目标机控制台的「配对信息与导出」导出 pairing.json，再在开发机 TUI 的 Profile 中导入。")


def rotate_token(*, show_credentials: bool = True) -> None:
    config = load_target_config()
    config["pairing_token"] = secrets.token_hex(16)
    atomic_json(target_config_path(), config)
    os.chmod(target_config_path(), 0o600)
    if show_credentials:
        _show_credentials(config)


def uninstall() -> None:
    run(["systemctl", "disable", "--now", "repo-offline-sync-boot.service"], check=False)
    run(["systemctl", "stop", "repo-offline-sync-scan.service"], check=False)
    for path in (*(SYSTEMD / name for name in SYSTEMD_UNITS), UDEV / UDEV_RULE):
        path.unlink(missing_ok=True)
    if _managed_target_command():
        TARGET_COMMAND.unlink(missing_ok=True)
    shutil.rmtree(LIB.parent, ignore_errors=True)
    shutil.rmtree(LIBEXEC, ignore_errors=True)
    config_dir = target_config_path().parent
    shutil.rmtree(config_dir, ignore_errors=True)
    run(["systemctl", "daemon-reload"], check=False)
    run(["udevadm", "control", "--reload-rules"], check=False)
    answer = input(f"Delete updater state at {target_state_root()}? [y/N]: ").strip().lower()
    if answer in {"y", "yes"}:
        shutil.rmtree(target_state_root(), ignore_errors=True)
    print("Repo Offline Sync target uninstalled.")


def interactive() -> None:
    _require_root()
    if not target_config_path().exists():
        install_or_repair()
        return
    print("Repo Offline Sync is already installed.")
    print("  [r] repair/reinstall runtime (default)")
    print("  [t] rotate pairing token")
    print("  [u] uninstall")
    print("  [q] quit")
    choice = input("Select: ").strip().lower() or "r"
    if choice == "r":
        install_or_repair()
    elif choice == "t":
        rotate_token()
    elif choice == "u":
        uninstall()
    elif choice == "q":
        return
    else:
        raise SyncError("invalid selection", 2)
