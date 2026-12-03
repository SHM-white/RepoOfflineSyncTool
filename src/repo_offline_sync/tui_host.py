"""Host dashboard and entry points into the existing CLI operations."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TypeAlias

from repo_offline_sync.cli import main as cli_main
from repo_offline_sync.configuration import profile_path, read_profile, repository_identity
from repo_offline_sync.core import SyncError
from repo_offline_sync.gitrepo import repository_source
from repo_offline_sync.media import (
    discover_media,
    discover_removable_candidates,
    initialize_media,
    media_mountpoint,
    media_root,
    read_media_marker,
)
from repo_offline_sync.profile_validation import profile_errors
from repo_offline_sync.tui_core import (
    MenuItem,
    TuiApp,
    confirm_dialog,
    prompt_input,
    run_with_pause,
    select_menu,
    show_message,
)
from repo_offline_sync.tui_state import TuiState

Repository: TypeAlias = tuple[Path, Path, str]


def _default_repo(state: TuiState) -> Repository | None:
    candidates = [Path(state.last_repo), Path(".")] if state.last_repo else [Path(".")]
    for path in candidates:
        try:
            return repository_source(path)
        except (OSError, RuntimeError, ValueError):
            continue
    return None


def _default_media(state: TuiState) -> Path | None:
    configured = os.environ.get("REPO_OFFLINE_SYNC_MEDIA")
    if configured:
        path = Path(configured)
        try:
            return media_mountpoint(path)
        except (OSError, RuntimeError, ValueError):
            return path
    if state.last_media:
        try:
            mount = media_mountpoint(Path(state.last_media))
            read_media_marker(mount)
            return mount
        except (OSError, RuntimeError, ValueError):
            pass
    ready = discover_media()
    return ready[0] if len(ready) == 1 else None


def _status(repo: Repository | None, media: Path | None) -> tuple[str, str, str]:
    repo_summary = f"[OK] 仓库：{repo[0]}" if repo else "[WARN] 仓库：未选择"
    profile_summary = "[WARN] Profile：未加载"
    if repo is not None:
        _, common, remote = repo
        try:
            profile = read_profile(profile_path(repository_identity(common, remote)))
            errors = profile_errors(profile) if profile is not None else []
        except (OSError, RuntimeError, ValueError):
            profile_summary = "[FAIL] Profile：无法读取"
        else:
            if profile is None:
                profile_summary = "[WARN] Profile：尚未初始化"
            elif errors:
                profile_summary = f"[FAIL] Profile：有 {len(errors)} 项校验错误"
            else:
                target = profile.get("target_id", "未设置")
                generation = profile.get("generation", 0)
                profile_summary = f"[OK] Profile：目标 {target} · 已发布第 {generation} 代"
    media_summary = "[WARN] 介质：未选择"
    if media is not None:
        try:
            marker = read_media_marker(media)
        except (OSError, RuntimeError, ValueError):
            media_summary = f"[WARN] 介质：{media} · 未就绪"
        else:
            media_summary = f"[OK] 介质：{media} · {marker['media_id']}"
    return repo_summary, media_summary, profile_summary


def _save_state(app: TuiApp, state: TuiState) -> None:
    try:
        state.save()
    except (OSError, RuntimeError, ValueError) as exc:
        show_message(app, "会话记忆", f"无法保存最近选择。\n{exc}", status="WARN")


def _select_repo(app: TuiApp, state: TuiState) -> Repository | None:
    items: list[MenuItem[Path | str]] = [
        MenuItem("输入 Git 仓库路径", "manual"),
        MenuItem("使用当前工作目录", Path(".")),
    ]
    if state.recent_repos:
        items.append(MenuItem("最近使用"))
        items.extend(MenuItem(path, Path(path)) for path in state.recent_repos)
    selected = select_menu(app, "选择仓库", items)
    if selected is None:
        return None
    if selected == "manual":
        path = prompt_input(app, "输入或拖入 Git 仓库路径", default=state.last_repo or str(Path.cwd()))
        if path is None:
            return None
        selected = Path(path)
    try:
        return repository_source(Path(selected))
    except (OSError, RuntimeError, ValueError) as exc:
        show_message(app, "选择仓库", str(exc), status="FAIL")
        return None


def _prepare_media(app: TuiApp, path: Path) -> Path | None:
    try:
        mount = media_mountpoint(path)
        marker_path = media_root(mount) / "media.json"
        if marker_path.exists() or marker_path.is_symlink():
            read_media_marker(mount)
            return mount
    except (OSError, RuntimeError, ValueError) as exc:
        show_message(app, "选择介质", str(exc), status="FAIL")
        return None
    if not confirm_dialog(app, f"初始化更新介质？ {mount}"):
        return None

    def initialize() -> None:
        marker = initialize_media(mount, explicit=True)
        print(f"已初始化 {mount} · media_id={marker['media_id']}")

    return mount if run_with_pause(app, "初始化更新介质", initialize) == 0 else None


def _select_media(app: TuiApp, current: Path | None) -> Path | None:
    items: list[MenuItem[Path | str]] = [MenuItem("输入已挂载的介质路径", "manual")]
    candidates = discover_removable_candidates()
    for initialized, heading in ((True, "已初始化介质"), (False, "其他移动介质")):
        group = [item for item in candidates if item.initialized == initialized]
        if group:
            items.append(MenuItem(heading))
        for item in group:
            summary = f"{item.mountpoint} {item.label or '无卷标'} · {item.filesystem}"
            if item.initialized:
                summary += f" · 就绪包 {item.ready_packages} · 回执 {item.receipts}"
            elif item.marker_error:
                summary += " · 介质标记无效"
            else:
                summary += " · 尚未初始化"
            badge = "OK" if item.initialized else ("FAIL" if item.marker_error else "WARN")
            items.append(MenuItem(summary, item.mountpoint, badge=badge, disabled=bool(item.marker_error)))
    selected = select_menu(app, "选择介质", items)
    if selected == "manual":
        path = prompt_input(app, "输入或拖入介质目录", default=str(current) if current else None)
        if not path:
            return None
        selected = Path(path)
    return _prepare_media(app, Path(selected)) if selected is not None else None


def run_host_tui() -> int:
    """Open the host dashboard, with a numbered menu when raw keys are unavailable."""
    app = TuiApp("Repo Offline Sync", breadcrumbs=("主机",))
    state = TuiState.load()
    repo, media = _default_repo(state), _default_media(state)
    while True:
        app.status = _status(repo, media)
        action = select_menu(app, "主菜单", [
            MenuItem("选择仓库", "repo"),
            MenuItem("选择介质", "media"),
            MenuItem("打包预览", "preview", disabled=repo is None),
            MenuItem("发布更新包", "package", disabled=repo is None),
            MenuItem("校验 Profile", "validate", disabled=repo is None),
            MenuItem("查看介质", "inspect", disabled=media is None),
            MenuItem("主机诊断", "doctor"),
            MenuItem("退出", "exit"),
        ])
        if action in {None, "exit"}:
            return 0
        if action == "repo":
            selected_repo = _select_repo(app, state)
            if selected_repo is not None:
                repo = selected_repo
                state.remember_repo(repo[0])
                _save_state(app, state)
            continue
        if action == "media":
            selected_media = _select_media(app, media)
            if selected_media is not None:
                media = selected_media
                state.last_media = str(media)
                _save_state(app, state)
            continue
        if repo is not None and state.last_repo != str(repo[0]):
            state.remember_repo(repo[0])
            _save_state(app, state)
        repo_arg = str(repo[0]) if repo else "."
        media_args = ["--media", str(media)] if media is not None else []
        if action == "preview":
            run_with_pause(app, "打包预览", lambda: cli_main(["package", repo_arg, *media_args, "--dry-run"]))
        elif action == "package":
            selected_media = _select_media(app, media) if media is None else _prepare_media(app, media)
            if selected_media is not None:
                media = selected_media
                app.status = _status(repo, media)
                if state.last_media != str(media):
                    state.last_media = str(media)
                    _save_state(app, state)
                if confirm_dialog(app, f"发布更新包？ {media}"):
                    args = ["package", repo_arg, "--media", str(media)]
                    run_with_pause(app, "发布更新包", lambda: cli_main(args), interactive=True)
        elif action == "validate":
            run_with_pause(app, "校验 Profile", lambda: cli_main(["profile", "validate", repo_arg]))
        elif action == "inspect":
            run_with_pause(app, "查看介质", lambda: cli_main(["media", "inspect", str(media)]))
        elif action == "doctor":
            run_with_pause(app, "主机诊断", lambda: cli_main(["doctor", repo_arg, *media_args]))
