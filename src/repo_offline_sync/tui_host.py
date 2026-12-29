"""Interactive console for preparing and publishing offline updates."""

from __future__ import annotations

import io
import json
import os
import shlex
from collections.abc import Callable
from contextlib import redirect_stdout
from dataclasses import dataclass, field
from math import isfinite
from pathlib import Path, PurePosixPath
from typing import Any, TypeAlias

from repo_offline_sync.bundle_audit import audit_package_bundles, format_bundle_audit
from repo_offline_sync.configuration import (
    config_root, default_profile, profile_path, read_profile, repository_identity, save_profile,
)
from repo_offline_sync.core import SyncError, load_json
from repo_offline_sync.deploy_simulator import format_simulation_report, simulate_deployment
from repo_offline_sync.doctor_host import doctor
from repo_offline_sync.gitrepo import git, read_only_worktree_status, repository_source
from repo_offline_sync.media import (
    RemovableCandidate, discover_removable_candidates, filesystem_for, initialize_media,
    local_media_entry, media_mountpoint, media_root, read_operational_marker, receipts,
)
from repo_offline_sync.media_maintenance import package_state, prune_media
from repo_offline_sync.media_verify import format_verification_report, verify_media
from repo_offline_sync.package_diff import diff_packages, format_package_diff_markdown, format_package_diff_text
from repo_offline_sync.packager import describe_publication, preview_publication, publish_preview
from repo_offline_sync.profile_tool import TEMPLATES, apply_template, load_pairing_json, remove_action
from repo_offline_sync.profile_validation import ACTION_PHASES, FAILURE_POLICIES, destination_risk, profile_errors
from repo_offline_sync.receipt_analytics import analyze_media_receipts, format_receipt_analytics
from repo_offline_sync.result_reporting import one_line, receipt_details
from repo_offline_sync.retention_planner import format_retention_plan, plan_retention
from repo_offline_sync.tui_core import (
    FormField, MenuItem, TuiApp, confirm_dialog, edit_form, prompt_input, run_with_pause, select_menu,
    show_message, text_viewer,
)
from repo_offline_sync.tui_state import TuiState

Repository: TypeAlias = tuple[Path, Path, str]
_ERRORS = (OSError, RuntimeError, ValueError)
_PROFILE_TEXT_FIELDS = {
    "target_id": "目标 ID",
    "pairing_token": "配对令牌",
    "destination": "目标机 Ubuntu 绝对路径",
    "service_user": "服务用户",
    "service_unit": "systemd 服务单元",
}
_PHASE_LABELS = {
    "preflight": "部署前检查",
    "build": "构建",
    "pre_activate": "切换前",
    "post_activate": "切换后",
    "health": "健康检查",
    "post_rollback": "回滚后",
}
_ACTION_CONTEXT = """目标机为每个动作设置以下变量。动作的 env 可以覆盖同名值。

ROS_SYNC_PACKAGE_ID        本次更新包 ID
ROS_SYNC_REPO_ID           根仓库 ID（兼容名称）
ROS_SYNC_ROOT_REPO_ID      根仓库 ID
ROS_SYNC_TARGET_ID         目标机 ID
ROS_SYNC_RELEASE_DIR       本次候选发布目录的绝对路径
ROS_SYNC_DESTINATION       配置的部署目标路径
ROS_SYNC_PREVIOUS_RELEASE  上一版本目录，首次部署时为空
ROS_SYNC_COMMIT            本次更新的根仓库提交
ROS_SYNC_GENERATION        本次发布代次
ROS_SYNC_PHASE             当前动作阶段
ROS_SYNC_ACTION_NAME       当前动作名称

argv 直接按数组传给目标机进程。若要读取上述变量，请在程序或脚本中访问环境。
"""
_MARKER_COMMAND = (
    "import os, sys; from pathlib import Path; "
    "Path(sys.argv[1]).write_text(os.environ[sys.argv[2]] + '\\n', encoding='utf-8')"
)


def _default_repo(state: TuiState) -> Repository | None:
    for path in filter(None, (state.last_repo, ".")):
        try:
            return repository_source(Path(path))
        except _ERRORS:
            continue
    return None


def _profile_file(repo: Repository) -> Path:
    _, common, remote = repo
    return profile_path(repository_identity(common, remote))


def _configured_repos() -> list[Path]:
    """Find checkout paths for stored profiles, including linked worktrees."""
    result: list[Path] = []
    for path in sorted((config_root() / "repos").glob("*.json")):
        try:
            profile = read_profile(path)
            common_path = profile.get("common_git_dir") if profile is not None else None
            if not isinstance(common_path, str) or not common_path:
                continue
            common = Path(common_path).resolve(strict=True)
            worktrees = git(common, "--git-dir", str(common), "worktree", "list", "--porcelain", "-z")
            for record in worktrees.split("\0\0"):
                entry, *attributes = record.split("\0")
                if entry.startswith("worktree ") and "bare" not in attributes:
                    checkout = Path(entry.removeprefix("worktree ")).resolve()
                    if checkout.is_dir():
                        result.append(checkout)
        except _ERRORS:
            continue
    return result


def _media_marker(mount: Path) -> dict[str, Any] | None:
    device = mount.stat().st_dev
    root = media_root(mount)
    try:
        local_media_entry(root, device, directory=True)
        (root / "media.json").lstat()
    except FileNotFoundError:
        return None
    return read_operational_marker(mount)


def _default_media(state: TuiState, candidates: list[RemovableCandidate]) -> Path | None:
    configured = os.environ.get("REPO_OFFLINE_SYNC_MEDIA")
    if configured:
        try:
            return media_mountpoint(Path(configured))
        except _ERRORS:
            pass
    if state.last_media:
        try:
            mount = media_mountpoint(Path(state.last_media))
            marker = _media_marker(mount)
            if state.last_media_id is None or (marker and marker["media_id"] == state.last_media_id):
                return mount
        except _ERRORS:
            pass
    if state.last_media_id is not None:
        matches = [item.mountpoint for item in candidates if item.media_id == state.last_media_id]
        if len(matches) == 1:
            return matches[0]
    ready = [item.mountpoint for item in candidates if item.initialized]
    usable = [item.mountpoint for item in candidates if not item.marker_error]
    if len(ready) == 1:
        return ready[0]
    return usable[0] if len(usable) == 1 else None


def _media_directory(mount: Path, name: str) -> Path:
    directory = media_root(mount) / name
    device = mount.stat().st_dev
    local_media_entry(directory.parent, device, directory=True)
    local_media_entry(directory, device, directory=True)
    return directory


def _inventory_counts(mount: Path) -> tuple[int, int, int]:
    device = mount.stat().st_dev
    packages = ready = 0
    for path in _media_directory(mount, "inbox").glob("pkg-*"):
        try:
            local_media_entry(path, device, directory=True)
        except _ERRORS:
            continue
        packages += 1
        try:
            local_media_entry(path / "READY.json", device)
        except _ERRORS:
            continue
        ready += 1
    _media_directory(mount, "results")
    return packages, ready, len(receipts(mount))


def _show_errors(app: TuiApp, title: str, errors: list[str]) -> None:
    text_viewer(app, title, "\n".join(f"[FAIL] {error}" for error in errors))


def _number(value: str, field: str, *, minimum: int) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise SyncError(f"{field} 必须是整数。", 2) from exc
    if number < minimum:
        raise SyncError(f"{field} 必须至少为 {minimum}。", 2)
    return number


def _argv(value: str) -> list[str]:
    try:
        args = json.loads(value) if value.lstrip().startswith("[") else shlex.split(value)
    except (ValueError, RecursionError) as exc:
        raise SyncError("argv 格式无效。请用空格拆参，或输入有效的 JSON 字符串数组。", 2) from exc
    if not isinstance(args, list) or not args or not all(isinstance(arg, str) for arg in args) or not args[0].strip():
        raise SyncError("argv 至少需要一个可执行命令，所有参数都必须是字符串。", 2)
    return args


def _action_env(value: str) -> dict[str, str]:
    try:
        entries = shlex.split(value)
    except ValueError as exc:
        raise SyncError("env 引号未闭合。请使用 KEY=VALUE，多项用空格分开。", 2) from exc
    env = {}
    for entry in entries:
        key, separator, content = entry.partition("=")
        if not key or not separator:
            raise SyncError("env 必须使用 KEY=VALUE。含空格的值可用引号括起。", 2)
        if key in env:
            raise SyncError(f"env 重复定义了 {key}。", 2)
        env[key] = content
    return env


def _marker_path_error(value: str) -> str | None:
    path = PurePosixPath(value)
    if not path.parts or path.is_absolute() or ".." in path.parts or "\\" in value or ":" in value:
        return "请输入发布目录内的非空相对 POSIX 文件路径。"
    return None


@dataclass
class HostConsole:
    app: TuiApp
    state: TuiState
    repo: Repository | None = None
    media: Path | None = None
    candidates: list[RemovableCandidate] = field(default_factory=list)

    def show_report(self, title: str, text: str) -> None:
        from repo_offline_sync.cli import _write_md_out

        text_viewer(self.app, title, text, markdown_writer=_write_md_out)

    def save_state(self) -> None:
        try:
            self.state.save()
        except _ERRORS as exc:
            show_message(self.app, "会话记忆", f"无法保存最近选择。\n{exc}", status="WARN")

    def refresh(self) -> None:
        previous = {item.mountpoint for item in self.candidates}
        self.candidates = discover_removable_candidates(include_inventory=False)
        if self.media in previous and all(item.mountpoint != self.media for item in self.candidates):
            self.media = None
        if self.media is None:
            self.media = _default_media(self.state, self.candidates)
        self.app.status = (*self.repo_summary(), *self.profile_summary(), *self.media_summary())

    def repo_summary(self) -> tuple[str, ...]:
        if self.repo is None:
            return ("[WARN] 仓库 · 未选择",)
        path = self.repo[0]
        try:
            branch = git(path, "symbolic-ref", "--short", "-q", "HEAD", check=False)
            commit = git(path, "rev-parse", "--short", "--verify", "HEAD", check=False)
            dirty, uncertain = read_only_worktree_status(path)
        except _ERRORS:
            return ("[FAIL] 仓库 · 无法读取 Git 状态", f"  {path}")
        checkout = branch or "分离 HEAD"
        worktree = f"dirty（{dirty} 项）" if dirty else "干净"
        if uncertain:
            worktree = f"{worktree} · {uncertain} 项待 Git 过滤器复核" if dirty else f"{uncertain} 项待 Git 过滤器复核"
        badge = "WARN" if dirty or uncertain or not commit else "OK"
        return (f"[{badge}] 仓库 · {checkout} @ {commit or '尚无提交'} · {worktree}", f"  {path}")

    def profile_summary(self) -> tuple[str, ...]:
        if self.repo is None:
            return ("[WARN] Profile · 未加载",)
        try:
            profile = read_profile(_profile_file(self.repo))
        except _ERRORS:
            return ("[FAIL] Profile · 无法读取，进入配置查看原因",)
        if profile is None:
            return ("[WARN] Profile · 尚未初始化",)
        errors = profile_errors(profile)
        if errors:
            return (f"[FAIL] Profile · {len(errors)} 项校验问题，进入配置查看",)
        total = sum(len(items) for items in profile.get("actions", {}).values())
        policy = profile.get("failure_policy", "rollback")
        return (
            f"[OK] Profile · {profile['target_id']} · {policy} · 动作 {total} 项",
            f"  目标路径 {profile['destination']}",
        )

    def media_summary(self) -> tuple[str, ...]:
        count = f"发现 {sum(item.removable for item in self.candidates)} 个可移动介质"
        if self.media is None:
            return (f"[WARN] 介质 · 未选择 · {count}",)
        try:
            mount = media_mountpoint(self.media)
            candidate = max(
                (item for item in self.candidates if mount.is_relative_to(item.mountpoint)),
                key=lambda item: len(item.mountpoint.parts), default=None,
            )
            marker = _media_marker(mount)
            label = candidate.label if candidate else ""
            filesystem = candidate.filesystem if candidate else filesystem_for(mount)
            if marker is None:
                status = f"[WARN] 介质 · offline-update/ 未初始化 · {count}"
            else:
                if filesystem == "unknown":
                    filesystem = marker.get("filesystem", "unknown")
                packages, ready, results = _inventory_counts(mount)
                status = f"[OK] 介质 · 已初始化 · 待更新包 {packages}（就绪标记 {ready}）· 回执 {results} · {count}"
        except _ERRORS:
            return (f"[FAIL] 介质 · 路径或布局不可用 · {count}", f"  {self.media}")
        return (status, f"  {mount} · {label or '无卷标或未识别'} · {filesystem}")

    # Repository selection

    def select_repo(self) -> bool:
        paths = dict.fromkeys([
            *(Path(path) for path in self.state.recent_repos),
            *_configured_repos(),
        ])
        items: list[MenuItem[Path | str]] = [
            MenuItem("输入或拖入新 Git 仓库目录", "manual"),
            MenuItem("使用当前工作目录", Path(".")),
        ]
        if paths:
            items.append(MenuItem("最近使用与已配置仓库"))
            items.extend(MenuItem(str(path), path, badge="当前" if self.repo and self.repo[0] == path else "") for path in paths)
        while (selected := select_menu(self.app, "切换 / 管理仓库", items)) is not None:
            if selected == "manual":
                entered = prompt_input(self.app, "输入或拖入 Git 仓库目录")
                if not entered:
                    continue
                selected = Path(entered)
            try:
                self.repo = repository_source(Path(selected))
            except _ERRORS as exc:
                show_message(self.app, "选择仓库", f"请选择有效的 Git 工作区。\n{exc}", status="FAIL")
                continue
            self.state.remember_repo(self.repo[0])
            self.save_state()
            return True
        return False

    def require_repo(self) -> Repository | None:
        if self.repo is not None:
            try:
                self.repo = repository_source(self.repo[0])
            except _ERRORS as exc:
                self.repo = None
                show_message(self.app, "仓库不可用", str(exc), status="WARN")
        if self.repo is None and confirm_dialog(self.app, "尚未选择仓库。现在选择？", default=True):
            self.select_repo()
        return self.repo

    # Package preview and publication

    def package_panel(self) -> None:
        repo = self.require_repo()
        if repo is None or not self.require_profile(repo):
            return
        if self.media is not None:
            try:
                media_mountpoint(self.media)
            except _ERRORS:
                show_message(self.app, "选择介质", f"上次选择的介质不可用：{self.media}", status="WARN")
                self.media = None
        if self.media is None and not self.select_media():
            return
        if self.media is None:
            return
        mount = media_mountpoint(self.media)
        preview = preview_publication(repo[0], mount)
        recommended = preview.recommended_full
        output = io.StringIO()
        with redirect_stdout(output):
            print(f"推荐策略：{'附带全量备用包' if recommended else '仅使用可用增量'}")
            describe_publication(preview, full=recommended)
        self.show_report("Dry-Run · 推荐打包计划", output.getvalue())
        while True:
            choice = select_menu(self.app, "选择打包策略", [
                MenuItem("按推荐策略打包（自动决定增量与全量）", "recommended"),
                MenuItem("强制附带全量备用包（--full）", "full"),
                MenuItem("仅生成增量包（--no-full）", "incremental"),
                MenuItem("取消返回", "cancel"),
            ], default=3)
            if choice in (None, "cancel"):
                return
            full = recommended if choice == "recommended" else choice == "full"
            if full != recommended:
                output = io.StringIO()
                with redirect_stdout(output):
                    describe_publication(preview, full=full)
                self.show_report("Dry-Run · 所选策略", output.getvalue())
                if not confirm_dialog(self.app, "按此计划发布更新包？"):
                    continue
            if preview.media_id is None:
                if not self.ensure_initialized(mount):
                    continue
                refreshed = preview_publication(repo[0], mount)
                if refreshed.profile != preview.profile or refreshed.incremental != preview.incremental:
                    show_message(self.app, "打包计划已变化", "请重新打开打包面板查看初始化后的计划。", status="WARN")
                    return
                preview = refreshed
            profile = preview.profile
            risky = destination_risk(profile["destination"], profile["service_user"])
            if risky:
                if not profile.get("danger_enabled") and not confirm_dialog(
                    self.app, f"启用高风险部署路径？ {profile['destination']}",
                ):
                    continue
                if not confirm_dialog(self.app, f"确认发布到高风险目标路径？ {profile['destination']}"):
                    continue

            def publish() -> None:
                publish_preview(preview, full=full, destination_confirmed=risky)

            if run_with_pause(self.app, "发布更新包", publish) == 0:
                self.remember_media(mount, preview.media_id)
            return

    def require_profile(self, repo: Repository) -> bool:
        profile = read_profile(_profile_file(repo))
        if profile is None:
            if not confirm_dialog(self.app, "此仓库尚无 Profile。现在从模板配置？", default=True):
                return False
        elif not (errors := profile_errors(profile)):
            return True
        else:
            _show_errors(self.app, "请先修正 Profile", errors)
        return self.profile_panel()

    # Profile editor and target pairing

    def profile_panel(self) -> bool:
        repo = self.require_repo()
        if repo is None:
            return False
        path = _profile_file(repo)
        original = read_profile(path)
        template = None
        if original is None:
            template = select_menu(self.app, "初始化 Profile · 选择模板", [MenuItem(name, name) for name in TEMPLATES])
            if template is None:
                return False
            _, common, remote = repo
            draft = default_profile(repository_identity(common, remote), common, remote)
        else:
            draft = original.copy()
            if errors := profile_errors(draft):
                _show_errors(self.app, "当前 Profile 校验问题", errors)
        position = 0
        while True:
            items = self.profile_fields(draft)
            title = f"Profile 配置 · {template or repo[0].name}"
            selection = select_menu(self.app, title, [MenuItem(label, index) for index, (_, label) in enumerate(items)], default=position)
            if selection is None:
                return False
            position = selection
            action, label = items[position]
            if action in ("validate", "save", "simulate"):
                updated = draft.copy()
                if template is not None:
                    updated["actions"] = {phase: [] for phase in ACTION_PHASES}
                    apply_template(updated, template)
                if action == "simulate":
                    self.simulate_profile_panel(updated)
                    continue
                errors = profile_errors(updated)
                if action == "validate":
                    report = [f"[FAIL] {error}" for error in errors] or ["[OK] Profile 配置校验通过。"]
                    destination = updated.get("destination")
                    service_user = updated.get("service_user")
                    if isinstance(service_user, str) and destination_risk(destination, service_user):
                        report.append(f"[WARN] 高风险部署路径：{destination}")
                    self.show_report(label, "\n".join(report))
                    continue
                if errors:
                    _show_errors(self.app, "Profile 校验失败 · 草稿已保留", errors)
                    continue
                try:
                    if read_profile(path) != original:
                        raise SyncError("磁盘上的 Profile 已更新，请返回并重新打开配置。", 2)
                    save_profile(path, updated)
                except _ERRORS as exc:
                    show_message(self.app, "保存 Profile", str(exc), status="FAIL")
                    continue
                show_message(self.app, "保存 Profile", f"校验通过，已保存。\n{path}")
                return True
            if action == "pairing":
                fields = self.import_pairing()
                if fields is not None:
                    draft.update(fields)
                    show_message(self.app, "导入配对", f"已填入目标 {fields['target_id']} 的 ID 和令牌，请校验并保存。")
            elif action == "persistent_paths":
                self.edit_persistent_paths(draft)
            elif action == "danger_enabled":
                draft[action] = draft.get(action) is not True
            elif action == "failure_policy":
                current = draft.get(action, "rollback")
                draft[action] = FAILURE_POLICIES[1] if current == FAILURE_POLICIES[0] else FAILURE_POLICIES[0]
            else:
                secret = action == "pairing_token"
                current = draft.get(action)
                value = prompt_input(
                    self.app, f"{_PROFILE_TEXT_FIELDS[action]} · 输入新值",
                    initial=current if isinstance(current, str) and not secret else "",
                    strip_path_quotes=action == "destination", secret=secret,
                )
                if value is not None:
                    draft[action] = value.strip()

    @staticmethod
    def profile_fields(draft: dict[str, Any]) -> list[tuple[str, str]]:
        fields = []
        for name, label in _PROFILE_TEXT_FIELDS.items():
            value = draft.get(name)
            shown = ("已设置" if value else "未设置") if name == "pairing_token" else value or "（空）"
            fields.append((name, f"{label} · {shown}"))
        paths = draft.get("persistent_paths", [])
        count = f"{len(paths)} 项" if isinstance(paths, list) else "格式错误"
        danger = draft.get("danger_enabled", False)
        fields.extend([
            ("failure_policy", f"失败策略 · {draft.get('failure_policy', 'rollback')}"),
            ("persistent_paths", f"保留路径 · {count}"),
            ("danger_enabled", f"允许高风险路径 · {('是' if danger else '否') if isinstance(danger, bool) else '格式错误'}"),
            ("pairing", "导入目标机配对文件"),
            ("validate", "校验 Profile 配置"),
            ("simulate", "离线模拟部署与回滚"),
            ("save", "校验并保存 Profile"),
        ])
        return fields

    def simulate_profile_panel(self, profile: dict[str, Any]) -> None:
        title = "离线模拟部署与回滚"
        fail_phase = prompt_input(self.app, "模拟失败阶段（例如 build 或 health，可留空）")
        if fail_phase is None:
            return
        fail_action = prompt_input(self.app, "模拟失败的动作名称（可留空）")
        if fail_action is None:
            return
        try:
            report = simulate_deployment(
                profile, fail_phase=fail_phase.strip() or None, fail_action=fail_action.strip() or None,
            )
        except _ERRORS as exc:
            show_message(self.app, title, str(exc), status="FAIL")
            return
        self.show_report(title, format_simulation_report(report))

    def edit_persistent_paths(self, draft: dict[str, Any]) -> None:
        current = draft.get("persistent_paths", [])
        paths = list(current) if isinstance(current, list) else []
        while True:
            items: list[MenuItem[int | str]] = [
                MenuItem("用英文逗号分隔的清单替换", "replace"),
                MenuItem("添加一条相对 POSIX 路径", "add"),
            ]
            items.extend(MenuItem(f"删除 {index + 1}. {path}", index) for index, path in enumerate(paths))
            action = select_menu(self.app, "保留路径 · 修改将写入 Profile 草稿", items)
            if action is None:
                return
            if action == "replace":
                initial = ", ".join(paths) if all(isinstance(path, str) for path in paths) else ""
                value = prompt_input(self.app, "逗号分隔的相对 POSIX 路径（可清空）", initial=initial)
                if value is None:
                    continue
                paths = [path.strip() for path in value.split(",") if path.strip()]
            elif action == "add":
                value = prompt_input(self.app, "添加相对 POSIX 路径")
                if not value or not value.strip():
                    continue
                paths.append(value.strip())
            elif confirm_dialog(self.app, f"从保留清单移除 {paths[action]}？"):
                paths.pop(action)
            else:
                continue
            draft["persistent_paths"] = paths

    def import_pairing(self) -> dict[str, str] | None:
        self.candidates = discover_removable_candidates(include_inventory=False)
        mounts = dict.fromkeys(
            mount for mount in (self.media, *(item.mountpoint for item in self.candidates)) if mount is not None
        )
        files: list[Path] = []
        for mount in mounts:
            try:
                device = mount.stat().st_dev
            except _ERRORS:
                continue
            for directory in (mount, media_root(mount)):
                try:
                    local_media_entry(directory, device, directory=True)
                    for path in sorted(directory.iterdir()):
                        name = path.name.lower()
                        if name.endswith(".json") and name.startswith(("pairing", "target")):
                            try:
                                local_media_entry(path, device)
                            except _ERRORS:
                                continue
                            files.append(path)
                except _ERRORS:
                    continue
        items: list[MenuItem[Path | str]] = [MenuItem(str(path), path) for path in dict.fromkeys(files)]
        items.append(MenuItem("输入或拖入配对 JSON 路径", "manual"))
        while (selected := select_menu(self.app, "导入目标机配对", items)) is not None:
            if selected == "manual":
                entered = prompt_input(self.app, "输入或拖入 pairing.json 路径")
                if not entered:
                    continue
                selected = Path(entered)
            try:
                return load_pairing_json(Path(selected))
            except _ERRORS as exc:
                show_message(self.app, "导入配对", str(exc), status="FAIL")
        return None


    # Deployment actions

    def actions_panel(self) -> None:
        repo = self.require_repo()
        if repo is None:
            return
        path = _profile_file(repo)
        if read_profile(path) is None and not self.require_profile(repo):
            return
        position = 0
        while (profile := read_profile(path)) is not None:
            actions = profile.get("actions", {})
            if not isinstance(actions, dict):
                _show_errors(self.app, "无法打开动作编辑器", profile_errors(profile))
                return
            items = []
            for phase in ACTION_PHASES:
                entries = actions.get(phase, [])
                count = f"{len(entries)} 项" if isinstance(entries, list) else "格式错误"
                items.append(MenuItem(f"{phase} · {_PHASE_LABELS[phase]} · {count}", phase))
            items.extend([
                MenuItem("查看全部阶段的动作清单", "all"),
                MenuItem("ROS_SYNC_* 动作上下文变量", "help"),
            ])
            option = select_menu(self.app, "自定义更新动作", items, default=position)
            if option is None:
                return
            position = next(index for index, item in enumerate(items) if item.value == option)
            if option == "help":
                text_viewer(self.app, "动作上下文变量", _ACTION_CONTEXT)
            elif option == "all":
                self.show_all_actions(actions, profile)
            else:
                self.action_stage(path, option)

    def show_all_actions(self, actions: dict[str, Any], profile: dict[str, Any]) -> None:
        lines = []
        for phase in ACTION_PHASES:
            entries = actions.get(phase, [])
            lines.append(f"{phase} · {_PHASE_LABELS[phase]}")
            if isinstance(entries, list):
                lines.extend(action_summary(index, item, profile, phase) for index, item in enumerate(entries, 1))
                if not entries:
                    lines.append("  无动作")
            else:
                lines.append("  [FAIL] 此阶段必须是数组")
            lines.append("")
        text_viewer(self.app, "全部动作", "\n".join(lines))

    def action_stage(self, path: Path, phase: str) -> None:
        while (profile := read_profile(path)) is not None:
            actions = profile.get("actions", {})
            entries = actions.get(phase, []) if isinstance(actions, dict) else None
            if not isinstance(entries, list):
                _show_errors(self.app, "无法打开此阶段", profile_errors(profile))
                return
            items: list[MenuItem[int | str]] = [
                MenuItem("从内置预设添加", "preset"),
                MenuItem("自定义添加动作", "custom"),
            ]
            if entries:
                items.append(MenuItem("现有动作"))
                items.extend(MenuItem(action_summary(index, item, profile, phase), index) for index, item in enumerate(entries, 1))
            option = select_menu(self.app, f"{phase} · {_PHASE_LABELS[phase]}", items)
            if option is None:
                return
            if option == "preset":
                self.add_action_preset(path, profile, phase)
            elif option == "custom":
                self.edit_new_action(path, profile, phase, "", [])
            else:
                item = entries[option - 1]
                details = action_summary(option, item, profile, phase)
                if isinstance(item, dict) and item.get("env"):
                    details += "\nenv " + json.dumps(item["env"], ensure_ascii=False)
                text_viewer(self.app, f"{phase} · 动作详情", details)
                action = select_menu(self.app, "动作操作", [MenuItem("返回阶段", "back"), MenuItem("删除此动作", "delete")])
                if action == "delete" and confirm_dialog(self.app, f"确认删除 {phase} 的第 {option} 项动作？"):
                    def delete() -> None:
                        if read_profile(path) != profile:
                            raise SyncError("Profile 已变化，请重新选择动作。", 2)
                        remove_action(path, profile, phase, name=None, index=option)

                    run_with_pause(self.app, "删除动作", delete)

    def add_action_preset(self, path: Path, profile: dict[str, Any], phase: str) -> None:
        unit = profile.get("service_unit", "")
        if not isinstance(unit, str):
            unit = ""
        presets = [
            ("post_activate", "写入部署版本标记", "write-deployed-version",
             ["python3", "-c", _MARKER_COMMAND, ".deployed-version", "ROS_SYNC_COMMIT"], 30),
            ("build", "CMake 配置 · 创建 build 目录", "cmake-configure",
             ["cmake", "-S", ".", "-B", "build"], 300),
            ("build", "CMake 构建 · 使用已配置的 build 目录", "cmake-build",
             ["cmake", "--build", "build", "--parallel", "2"], 1200),
            ("build", "通用构建 · make 或自定义构建命令", "build",
             ["make", "-j2"], 1200),
            ("health", "检查 systemd 服务存活", "service-health",
             ["systemctl", "is-active", "--quiet", "--", unit], 30),
            ("health", "重载 systemd 服务", "service-reload",
             ["systemctl", "reload", "--", unit], 60),
            ("post_rollback", "在失败版本写入回滚告警标记", "write-rollback-warning",
             ["python3", "-c", _MARKER_COMMAND, ".rollback-warning", "ROS_SYNC_PACKAGE_ID"], 30),
        ]
        presets.sort(key=lambda preset: preset[0] != phase)
        index = select_menu(self.app, "动作预设", [
            MenuItem(f"{stage} · {label}", number)
            for number, (stage, label, _, _, _) in enumerate(presets)
        ])
        if index is None:
            return
        stage, _, name, argv, timeout = presets[index]
        if argv[0] == "systemctl":
            unit = prompt_input(self.app, "systemd 单元（例如 app.service）", initial=unit)
            if not unit or not unit.strip():
                return
            argv[-1] = unit.strip()
        elif argv[0] == "python3":
            filename = prompt_input(self.app, "发布目录内的标记文件路径", initial=argv[3], validate=_marker_path_error)
            if not filename:
                return
            argv[3] = filename
        self.edit_new_action(path, profile, stage, name, argv, timeout)

    def edit_new_action(
        self, path: Path, profile: dict[str, Any], phase: str, name: str, argv: list[str], timeout: int = 300,
    ) -> None:
        values: dict[str, str | bool] = {
            "phase": phase, "name": name, "argv": json.dumps(argv, ensure_ascii=False) if argv else "",
            "cwd": ".", "timeout": str(timeout), "user": "", "env": "",
        }
        actions = profile.get("actions", {})
        while True:
            fields = [
                FormField("phase", "阶段", values["phase"], choices=ACTION_PHASES),
                FormField("name", "动作名称", values["name"]),
                FormField("argv", "argv（空格拆参或 JSON 数组，禁止 sh -c）", values["argv"]),
                FormField("cwd", "工作目录 · 发布目录内的相对 POSIX 路径", values["cwd"], path=True),
                FormField("timeout", "超时秒数", values["timeout"]),
                FormField("user", "执行用户 · 留空继承 service_user", values["user"]),
                FormField("env", "环境变量 · 多个 KEY=VALUE 用空格分开", values["env"]),
            ]
            edited = edit_form(self.app, "添加动作", fields, submit_label="校验并添加")
            if edited is None:
                return
            values = edited
            phase = str(values["phase"])
            items = actions.get(phase, [])
            if not isinstance(items, list):
                _show_errors(self.app, "无法添加到此阶段", profile_errors(profile))
                continue
            try:
                item = {
                    "name": str(values["name"]).strip(),
                    "argv": _argv(str(values["argv"])),
                    "cwd": str(values["cwd"]),
                    "timeout": _number(str(values["timeout"]), "timeout", minimum=1),
                    "env": _action_env(str(values["env"])),
                }
            except SyncError as exc:
                _show_errors(self.app, "动作输入有误 · 草稿已保留", [str(exc)])
                continue
            if user := str(values["user"]).strip():
                item["user"] = user
            updated = profile | {"actions": {**actions, phase: [*items, item]}}
            if errors := profile_errors(updated):
                _show_errors(self.app, "动作校验失败 · 草稿已保留", errors)
                continue
            if read_profile(path) != profile:
                raise SyncError("Profile 已变化，请重新打开动作编辑器。", 2)
            try:
                save_profile(path, updated)
            except _ERRORS as exc:
                show_message(self.app, "保存动作", str(exc), status="FAIL")
                continue
            show_message(self.app, "保存动作", f"已添加 {phase} / {item['name']}")
            return

    # Removable media

    def select_media(self) -> bool:
        self.candidates = discover_removable_candidates()
        items: list[MenuItem[Path | str]] = [MenuItem("输入或拖入自定义介质目录", "manual")]
        listed = set()
        if self.candidates:
            items.append(MenuItem("自动发现的介质"))
        for candidate in self.candidates:
            mount = candidate.mountpoint
            listed.add(mount)
            if candidate.marker_error:
                status, badge = "标记无效", "FAIL"
            elif candidate.initialized:
                status, badge = f"就绪包 {candidate.ready_packages} · 回执 {candidate.receipts}", "OK"
            else:
                status, badge = "未初始化", "WARN"
            current = " · 当前" if mount == self.media else ""
            items.append(MenuItem(
                f"{mount} · {candidate.label or '无卷标'} · {candidate.filesystem} · {status}{current}", mount, badge=badge,
            ))
        history = [Path(path) for path in (self.state.last_media, *self.state.recent_media) if path]
        manual = dict.fromkeys(path for path in (self.media, *history) if path is not None and path not in listed)
        if manual:
            items.append(MenuItem("当前 / 最近使用的自定义路径"))
            items.extend(MenuItem(str(path), path) for path in manual)
        while (selected := select_menu(self.app, "选择更新介质", items)) is not None:
            if selected == "manual":
                entered = prompt_input(self.app, "输入或拖入更新介质目录")
                if not entered:
                    continue
                selected = Path(entered)
            try:
                mount = media_mountpoint(Path(selected))
                marker = _media_marker(mount)
            except _ERRORS as exc:
                show_message(self.app, "选择介质", str(exc), status="FAIL")
                continue
            self.media = mount
            self.remember_media(mount, marker["media_id"] if marker else None)
            return True
        return False

    def remember_media(self, mount: Path, media_id: str | None) -> None:
        if self.state.last_media != str(mount) or self.state.last_media_id != media_id:
            self.state.remember_media(mount, media_id)
            self.save_state()

    def ensure_initialized(self, mount: Path) -> bool:
        if _media_marker(mount) is not None:
            return True
        if not confirm_dialog(self.app, f"在此介质初始化 offline-update/？ {mount}"):
            return False

        media_id: str | None = None

        def initialize() -> None:
            nonlocal media_id
            if _media_marker(mount) is not None:
                raise SyncError("介质状态已变化，请重新选择后再操作。", 2)
            device = mount.stat().st_dev
            for name in ("inbox", "results", "staging"):
                try:
                    local_media_entry(media_root(mount) / name, device, directory=True)
                except FileNotFoundError:
                    continue
            marker = initialize_media(mount, explicit=True)
            media_id = marker["media_id"]
            print(f"已初始化 {media_root(mount)} · media_id={media_id}")

        if run_with_pause(self.app, "初始化更新介质", initialize) != 0:
            return False
        self.remember_media(mount, media_id)
        return True

    def media_panel(self) -> None:
        while True:
            items = [
                MenuItem("选择 / 切换介质", "select"),
                MenuItem("初始化 offline-update/", "initialize", disabled=self.media is None),
                MenuItem("浏览待更新包 · inbox/", "inbox", disabled=self.media is None),
                MenuItem("比较两个更新包（diff）", "diff", disabled=self.media is None),
                MenuItem("浏览历史回执 · results/", "results", disabled=self.media is None),
                MenuItem("回执统计与耗时分析", "stats", disabled=self.media is None),
                MenuItem("容量预算与保留建议", "retention", disabled=self.media is None),
                MenuItem("深度校验介质与更新包（只读）", "verify", disabled=self.media is None),
                MenuItem("审计 Git bundle 与 LFS 引用", "audit_bundles", disabled=self.media is None),
                MenuItem("预览并安全清理旧包与回执", "prune", disabled=self.media is None),
            ]
            title = f"移动介质 · {self.media}" if self.media else "移动介质管理 · 未选择"
            choice = select_menu(self.app, title, items)
            if choice is None:
                return
            if choice == "select":
                if self.select_media() and self.media is not None and _media_marker(self.media) is None:
                    self.ensure_initialized(self.media)
                continue
            if self.media is None:
                continue
            try:
                mount = self.media if choice in ("verify", "stats", "retention") else media_mountpoint(self.media)
                if choice == "initialize":
                    if _media_marker(mount) is not None:
                        show_message(self.app, "初始化介质", f"此介质已初始化：{mount}")
                    else:
                        self.ensure_initialized(mount)
                elif choice == "verify":
                    self.verify_media_panel(mount)
                elif choice == "stats":
                    report = analyze_media_receipts(mount)
                    self.show_report("回执统计与耗时分析", format_receipt_analytics(report))
                elif choice == "retention":
                    self.retention_panel(mount)
                elif _media_marker(mount) is None:
                    show_message(self.app, "介质尚未初始化", "请先在介质管理中初始化 offline-update/。", status="WARN")
                elif choice == "inbox":
                    self.browse_packages(mount)
                elif choice == "audit_bundles":
                    self.audit_bundles_panel(mount)
                elif choice == "diff":
                    self.compare_packages(mount)
                elif choice == "results":
                    self.browse_receipts(mount)
                else:
                    self.prune_panel(mount)
            except (*_ERRORS, SyncError) as exc:
                show_message(self.app, "移动介质管理", str(exc), status="FAIL")

    def verify_media_panel(self, mount: Path) -> None:
        report = verify_media(mount)
        self.show_report("介质深度校验", format_verification_report(report))

    def audit_bundles_panel(self, mount: Path) -> None:
        title = "审计 Git bundle 与 LFS 引用"
        directory = _media_directory(mount, "inbox")
        device = mount.stat().st_dev
        items = []
        for path in sorted(directory.glob("pkg-*")):
            try:
                local_media_entry(path, device, directory=True)
            except (*_ERRORS, SyncError):
                continue
            items.append(MenuItem(path.name, path))

        if not items:
            show_message(self.app, title, "inbox/ 中没有可审计的更新包。", status="WARN")
            return
        if (package := select_menu(self.app, title, items)) is not None:
            report = audit_package_bundles(package)
            self.show_report(title, format_bundle_audit(report))

    def retention_panel(self, mount: Path) -> None:
        title = "容量预算与保留建议"
        plan = self._prompt_retention_plan(mount, title)
        if plan is not None:
            self.show_report(title, format_retention_plan(plan))

    def _prompt_retention_plan(self, mount: Path, title: str):
        budget = prompt_input(self.app, "总容量预算（MiB）")
        if budget is None:
            return None
        try:
            budget_mb = float(budget)
            if not isfinite(budget_mb) or budget_mb < 0:
                raise SyncError("总容量预算必须是非负有限数值。", 2)
            total_budget_bytes = int(budget_mb * 1024 * 1024)
            reserve = prompt_input(self.app, "预留比例（0–100%，留空使用 15%）", initial="15")
            if reserve is None:
                return None
            reserve_pct = float(reserve.strip() or "15")
            if not 0 <= reserve_pct <= 100:
                raise SyncError("预留比例必须在 0 到 100 之间。", 2)
            return plan_retention(mount, total_budget_bytes=total_budget_bytes, reserve_pct=reserve_pct)
        except (ValueError, OverflowError, SyncError) as exc:
            show_message(self.app, title, str(exc), status="FAIL")
            return None

    def browse_packages(self, mount: Path) -> None:
        directory = _media_directory(mount, "inbox")
        marker = read_operational_marker(mount)
        device = mount.stat().st_dev
        items = []
        for path in sorted(directory.glob("pkg-*")):
            try:
                repo_id, generation, ready = package_state(path, marker["media_id"], device)
                manifest = load_json(path / "manifest.json")
            except _ERRORS as exc:
                details = f"[FAIL] 无法读取或校验更新包\n{exc}"
                items.append(MenuItem(path.name, (path.name, details), badge="FAIL"))
                continue
            commit = manifest.get("target_commit", "?") if isinstance(manifest, dict) else "?"
            status = "就绪" if ready else "未就绪"
            details = f"路径 {path}\n根仓库 {repo_id}\n发布代次 {generation}\n提交 {commit}\n状态 {status}"
            items.append(MenuItem(f"{path.name} · 第 {generation} 代 · {status}", (path.name, details), badge="OK" if ready else "WARN"))
        if not items:
            show_message(self.app, "待更新包", "inbox/ 中没有更新包。")
            return
        while (selected := select_menu(self.app, "待更新包 · inbox/", items)) is not None:
            text_viewer(self.app, *selected)

    def compare_packages(self, mount: Path) -> None:
        title = "比较两个更新包（diff）"
        directory = _media_directory(mount, "inbox")
        device = mount.stat().st_dev
        packages = []
        for path in sorted(directory.glob("pkg-*")):
            try:
                local_media_entry(path, device, directory=True)
            except (*_ERRORS, SyncError):
                continue
            packages.append(path)

        if len(packages) < 2:
            show_message(self.app, title, "inbox/ 中至少需要两个 pkg-* 更新包才能比较。", status="WARN")
            return

        pkg_a = select_menu(self.app, "选择更新包 A（基准）", [MenuItem(path.name, path) for path in packages])
        if pkg_a is None:
            return
        pkg_b = select_menu(self.app, "选择更新包 B（对比）", [
            MenuItem(path.name, path) for path in packages if path != pkg_a
        ])
        if pkg_b is None:
            return

        report = diff_packages(pkg_a, pkg_b)
        text_viewer(self.app, title, format_package_diff_text(report))
        if not confirm_dialog(self.app, "保存 Markdown 差异报告？"):
            return
        entered = prompt_input(self.app, "Markdown 报告保存路径（请输入新文件路径）", initial="package-diff.md")
        if entered is None or not entered.strip():
            return

        destination = Path(entered.strip()).expanduser()
        markdown = format_package_diff_markdown(report)
        with destination.open("x", encoding="utf-8") as output:
            output.write(markdown)
        show_message(self.app, title, f"已保存 Markdown 差异报告：{destination}")

    def browse_receipts(self, mount: Path) -> None:
        _media_directory(mount, "results")
        history = sorted(
            receipts(mount),
            key=lambda item: item["finished_at"] if type(item.get("finished_at")) is int else 0,
            reverse=True,
        )
        if not history:
            show_message(self.app, "历史回执", "results/ 中没有可读取的回执。")
            return
        items = []
        for index, item in enumerate(history):
            badge = "OK" if item.get("status") in ("success", "no-op") else "WARN"
            label = f"{item.get('package_id', '?')} · 第 {item.get('generation', '?')} 代 · {item.get('status', '?')}"
            items.append(MenuItem(one_line(label), index, badge=badge))
        while (index := select_menu(self.app, "历史回执 · results/", items)) is not None:
            self.show_report("回执详情 · actions_report", receipt_details(history[index]))

    def prune_panel(self, mount: Path) -> None:
        values = {"keep_packages": "2", "keep_receipts": "10", "clean_staging": False}
        if confirm_dialog(self.app, "是否按容量预算自动推荐保留代数？"):
            title = "容量预算与保留建议"
            plan = self._prompt_retention_plan(mount, title)
            if plan is None:
                return
            recommended_keep_packages = plan.recommended_keep_packages
            if recommended_keep_packages is None:
                show_message(self.app, title, "无法按容量预算推荐保留代数，预填保留 1 代。", status="WARN")
                recommended_keep_packages = 1
            values["keep_packages"] = str(recommended_keep_packages)
        while True:
            edited = edit_form(self.app, "安全清理选项", [
                FormField("keep_packages", "每个根仓库保留的就绪代数", values["keep_packages"]),
                FormField("keep_receipts", "保留的最近回执数", values["keep_receipts"]),
                FormField("clean_staging", "清理 pkg-*.partial 暂存目录", values["clean_staging"]),
            ], submit_label="预览清理清单")
            if edited is None:
                return
            values = edited
            try:
                keep_packages = _number(str(values["keep_packages"]), "保留就绪代数", minimum=0)
                keep_receipts = _number(str(values["keep_receipts"]), "保留回执数", minimum=0)
            except SyncError as exc:
                _show_errors(self.app, "清理选项有误", [str(exc)])
                continue
            break
        clean_staging = bool(values["clean_staging"])
        output = io.StringIO()
        with redirect_stdout(output):
            preview = prune_media(
                mount, keep_packages=keep_packages, keep_receipts=keep_receipts, clean_staging=clean_staging, dry_run=True,
            )
        self.show_report(f"清理预览 · {mount}", output.getvalue())
        if not preview.entries or not confirm_dialog(self.app, f"永久清理预览中的 {len(preview.entries)} 项？"):
            return

        def execute() -> None:
            prune_media(
                mount, keep_packages=keep_packages, keep_receipts=keep_receipts, clean_staging=clean_staging,
                dry_run=False, expected_preview=preview,
            )

        run_with_pause(self.app, "清理旧包与回执", execute)

    def doctor_panel(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output):
            doctor(self.repo[0] if self.repo else Path("."), self.media, json_output=False)
            if self.media is None and not os.environ.get("REPO_OFFLINE_SYNC_MEDIA"):
                print("[WARN] 尚未选择介质。可在移动介质管理中选择后重新自检。")
        self.show_report("主机环境与配置自检", output.getvalue())

    def run(self) -> int:
        if self.repo is not None and self.state.last_repo != str(self.repo[0]):
            self.state.remember_repo(self.repo[0])
            self.save_state()
        panels: list[tuple[str, Callable[[], object]]] = [
            ("一键预览与打包更新", self.package_panel),
            ("切换 / 管理仓库", self.select_repo),
            ("Profile 配置与目标机配对", self.profile_panel),
            ("自定义更新完成动作", self.actions_panel),
            ("移动介质管理", self.media_panel),
            ("环境与配置自检", self.doctor_panel),
        ]
        position = 0
        while True:
            self.refresh()
            items = [MenuItem(label, index) for index, (label, _) in enumerate(panels)]
            items.extend([MenuItem("查看完整概览", len(panels)), MenuItem("退出", len(panels) + 1)])
            action = select_menu(self.app, "主机仪表盘", items, default=position, refresh=self.refresh)
            if action in (None, len(panels) + 1):
                return 0
            position = action
            overview = "\n".join(self.app.status)
            self.app.status = ()
            if action == len(panels):
                self.show_report("主机概览", overview)
                continue
            title, panel = panels[action]
            try:
                panel()
            except _ERRORS as exc:
                show_message(self.app, title, str(exc), status="FAIL")


def action_summary(number: int, item: Any, profile: dict[str, Any], phase: str) -> str:
    if not isinstance(item, dict):
        return f"{number}. [FAIL] 动作必须是对象"
    name = item.get("name", f"{phase}-{number}")
    argv = json.dumps(item.get("argv"), ensure_ascii=False)
    user = item.get("user", profile.get("service_user", "?"))
    return f"{number}. {name} · argv {argv} · cwd {item.get('cwd', '.')} · timeout {item.get('timeout', 300)} 秒 · user {user}"


def run_host_tui() -> int:
    """Open the host console, using numbered menus when raw keys are unavailable."""
    app = TuiApp("Repo Offline Sync", breadcrumbs=("主机",))
    state = TuiState.load()
    return HostConsole(app, state, repo=_default_repo(state)).run()
