"""Operator console for an installed Ubuntu target."""

from __future__ import annotations

import argparse
import io
import os
import stat
import sys
from contextlib import redirect_stderr, redirect_stdout, suppress
from pathlib import Path
from textwrap import indent
from typing import Any

from repo_offline_sync import doctor_target, installer
from repo_offline_sync.configuration import (
    load_target_config, pairing_command, pairing_document, target_config_path, target_state_root,
)
from repo_offline_sync.core import SyncError, canonical_json
from repo_offline_sync.media import discover_removable_candidates
from repo_offline_sync.media_verify import format_verification_report, verify_media
from repo_offline_sync.receipt_analytics import analyze_media_receipts, format_receipt_analytics
from repo_offline_sync.result_reporting import one_line, receipt_details, root_commit
from repo_offline_sync.status import read_receipt_history, read_target_snapshot
from repo_offline_sync.tui_core import (
    MenuItem, TuiApp, confirm_dialog, prompt_input, run_with_pause, select_menu, show_message, text_viewer,
)

_ERRORS = (OSError, RuntimeError, ValueError)
_MEDIA_VERIFY_TITLE = "校验已挂载同步介质（media verify）"
_PAIRING_NAME = "pairing.json"
_ROOT_HINT = "请使用 sudo repo-sync-target 运行目标机控制台"
_SCAN_RESULTS = {
    0: "扫描结束。请根据扫描输出和更新历史确认是否有新包已应用。",
    2: "扫描中断，或目标机配置、权限或系统工具需要检查。",
    3: "更新包被拒绝，请查看回执中的失败原因。",
    4: "目标机缺少增量基准，请在开发机打包时附带全量备用包。",
    5: "更新失败，已回滚到旧版本。",
    6: "更新失败，已保留失败现场。",
    7: "事务恢复失败，请检查回执和扫描服务日志。",
    8: "扫描或介质 I/O 失败，请检查下方输出。",
}


def _config_file(path: Path) -> os.stat_result:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise SyncError(f"目标配置必须是普通文件：{path}", 2)
    return info


def _write_pairing(path: Path, document: dict[str, str], expected_directory: os.stat_result) -> None:
    """Create a private export without following links or replacing a file."""
    parent = path.parent
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(parent.anchor, directory_flags)
    try:
        for part in parent.parts[1:]:
            opened = os.open(part, directory_flags, dir_fd=directory)
            os.close(directory)
            directory = opened
        if not os.path.samestat(expected_directory, os.fstat(directory)):
            raise SyncError("导出目录已更换或介质已卸载，请重新选择。", 2)

        try:
            descriptor = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        except FileExistsError as exc:
            raise SyncError(f"导出路径已存在，请另选文件名：{path}", 2) from exc
        with os.fdopen(descriptor, "wb") as stream:
            created = os.fstat(descriptor)
            try:
                if stat.S_IMODE(created.st_mode) != 0o600:
                    try:
                        os.fchmod(descriptor, 0o600)
                    except OSError as exc:
                        raise SyncError("无法设置文件权限为 0600，请更换路径或检查介质挂载权限。", 2) from exc
                if stat.S_IMODE(os.fstat(descriptor).st_mode) != 0o600:
                    raise SyncError("导出位置无法提供 0600 权限，请选择其他路径或调整介质挂载权限。", 2)
                stream.write(canonical_json(document))
                stream.flush()
                # On Unix filesystems, let the invoking sudo user read the export.
                uid, gid = os.environ.get("SUDO_UID", ""), os.environ.get("SUDO_GID", "")
                if created.st_uid == 0 and uid.isdecimal() and gid.isdecimal() and int(uid) != 0:
                    with suppress(OSError):
                        os.fchown(descriptor, int(uid), int(gid))
                os.fsync(descriptor)
                os.fsync(directory)
            except BaseException:
                with suppress(FileNotFoundError):
                    current = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
                    if os.path.samestat(created, current):
                        os.unlink(path.name, dir_fd=directory)
                raise
    finally:
        os.close(directory)


class TargetConsole:
    def __init__(self, *, can_manage: bool) -> None:
        self.app = TuiApp("Repo Offline Sync", breadcrumbs=("目标机",))
        self.config_path = target_config_path()
        self.root = target_state_root()
        self.can_manage = can_manage

    def pairing_config(self) -> dict[str, Any]:
        _config_file(self.config_path)
        return load_target_config(self.config_path)

    def overview(self) -> tuple[str, ...]:
        target_id = "未知"
        try:
            info = _config_file(self.config_path)
            mode = stat.S_IMODE(info.st_mode)
            badge = "OK" if info.st_uid == 0 and mode == 0o600 else "FAIL"
            permissions = f"[{badge}] uid={info.st_uid} · mode={mode:04o} · {self.config_path}"
            target_id = pairing_document(load_target_config(self.config_path))["target_id"]
        except _ERRORS as exc:
            permissions = f"[FAIL] {self.config_path} · {one_line(exc)}"
        try:
            snapshot = read_target_snapshot(target_id, self.root, history_limit=1)
            latest = next(iter(snapshot["history"]), {})
            pending = snapshot["pending_results"]
            unfinished = len(snapshot["unfinished_transactions"])
            state = (
                f"待回写回执 {pending} · 未完成事务 {unfinished}",
                f"last_status {one_line(latest.get('status')) or '—'}",
                f"last_package {one_line(latest.get('package_id')) or '—'}",
                f"active_release {one_line(snapshot['active_release']) or '—'}",
            )
        except _ERRORS as exc:
            state = (f"[FAIL] 无法读取目标机状态 · {one_line(exc)}",)
        mode_hint = () if self.can_manage else ("[WARN] 沙盒只读模式",)
        return (f"target_id {target_id}", *state, permissions, *mode_hint)

    def _view_report(self, title: str, text: str) -> None:
        def write_markdown(path: Path, report: str) -> None:
            markdown = f"# {title}\n\n{indent(report.rstrip(), '    ')}\n"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x", encoding="utf-8") as stream:
                stream.write(markdown)

        text_viewer(self.app, title, text, markdown_writer=write_markdown)

    def doctor_panel(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            doctor_target.main([])
        self._view_report("状态总览与只读诊断", "\n".join((*self.overview(), "", output.getvalue())))

    def history_panel(self) -> None:
        history = read_receipt_history(self.root)
        if not history:
            show_message(self.app, "更新历史", f"{self.root / 'results'} 中没有可读取的更新回执。")
            return
        items = []
        for index, receipt in enumerate(history):
            status = one_line(receipt.get("status")) or "未知"
            generation = one_line(receipt.get("generation")) or "—"
            commit = one_line(root_commit(receipt))[:12] or "—"
            package = one_line(receipt.get("package_id")) or "—"
            badge = "OK" if status in ("success", "no-op") else "FAIL"
            items.append(MenuItem(f"{status} · 代 {generation} · {commit} · {package}", index, badge=badge))
        position = 0
        while (choice := select_menu(self.app, "更新历史 · 最新在前", items, default=position)) is not None:
            position = choice
            self._view_report("回执与自定义动作日志", receipt_details(history[choice]))

    def select_mounted_media(self, title: str) -> Path | None:
        items = []
        for candidate in discover_removable_candidates(include_inventory=False):
            mount = candidate.mountpoint
            if candidate.removable and mount.is_mount() and (mount / "offline-update" / "media.json").is_file():
                items.append(MenuItem(f"{mount} · {candidate.label or candidate.filesystem}", mount))
        if not items:
            show_message(self.app, title, "未找到已挂载的更新介质。")
            return None

        return select_menu(self.app, f"{title} · 选择介质", items)

    def verify_media_panel(self) -> None:
        media_path = self.select_mounted_media(_MEDIA_VERIFY_TITLE)
        if media_path is None:
            return
        report = verify_media(media_path)
        self._view_report(_MEDIA_VERIFY_TITLE, format_verification_report(report))

    def receipt_analytics_panel(self) -> None:
        title = "查看回执统计摘要"
        media_path = self.select_mounted_media(title)
        if media_path is None:
            return
        report = analyze_media_receipts(media_path)
        text_viewer(self.app, title, format_receipt_analytics(report))

    def pairing_panel(self) -> None:
        config = self.pairing_config()
        fields = pairing_document(config)
        command = pairing_command(config)
        text_viewer(self.app, "配对信息", "\n".join((
            f"target_id       {fields['target_id']}",
            f"pairing_token   {fields['pairing_token']}",
            "",
            "开发机应用仓库中（先把工具的 src 加入 PYTHONPATH，并初始化 Profile）：",
            command,
        )))
        items = [MenuItem("打印单行配对命令", "command")]
        if self.can_manage:
            items.append(MenuItem("导出 pairing.json", "export"))
        while (choice := select_menu(self.app, "配对信息与导出", items)) is not None:
            if choice == "command":
                run_with_pause(
                    self.app, "开发机配对命令", lambda: print(pairing_command(self.pairing_config())), interactive=True,
                )
            else:
                try:
                    self.export_pairing()
                except _ERRORS as exc:
                    show_message(self.app, "导出配对文件", str(exc), status="FAIL")

    def export_pairing(self) -> None:
        from repo_offline_sync.scan_target import _lock

        mounts: dict[Path, os.stat_result] = {}
        items: list[MenuItem[Path | str]] = []
        for candidate in discover_removable_candidates(include_inventory=False):
            mount = candidate.mountpoint
            if candidate.removable and mount.is_mount():
                try:
                    mounts[mount] = mount.lstat()
                except OSError:
                    continue
                items.append(MenuItem(f"{mount} · {candidate.label or candidate.filesystem}", mount))
        items.append(MenuItem("输入导出文件路径 / 已有目录", "manual"))
        selected = select_menu(self.app, "导出 pairing.json · 选择位置", items)
        if selected is None:
            return
        on_media = isinstance(selected, Path)
        if on_media:
            path = selected / _PAIRING_NAME
            expected_directory = mounts[selected]
        else:
            entered = prompt_input(self.app, "导出位置", default=str(Path.cwd() / _PAIRING_NAME))
            if not entered:
                return
            path = Path(entered).expanduser()
            if path.is_dir():
                path /= _PAIRING_NAME
            path = Path(os.path.abspath(path))
            expected_directory = path.parent.lstat()
        with _lock():
            if on_media and not path.parent.is_mount():
                raise SyncError("介质已卸载，请重新挂载后导出。", 2)
            _write_pairing(path, pairing_document(self.pairing_config()), expected_directory)
        show_message(
            self.app, "导出配对文件",
            f"已保存 {path}\n在开发机 TUI 选择「Profile 配置与目标机配对 → 导入目标机配对文件」。",
        )

    def scan_panel(self) -> None:
        if not confirm_dialog(self.app, "立即扫描介质？扫描可能卸载介质并应用待更新包。"):
            return
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            try:
                from repo_offline_sync import scan_target

                code = scan_target.main()
            except KeyboardInterrupt:
                code = 2
                print("扫描已中断。下次扫描将检查未完成事务。")
            except Exception as exc:
                code = 8
                print(f"扫描异常 · {type(exc).__name__} · {exc}")
        badge = "FAIL" if code else "OK"
        summary = _SCAN_RESULTS.get(code, "请查看扫描输出和服务日志。")
        detail = output.getvalue().rstrip() or "本次扫描没有额外输出。"
        text_viewer(self.app, "手动扫描结果", f"[{badge}] 退出码 {code} · {summary}\n\n{detail}")

    def maintenance_panel(self) -> bool:
        items = [
            MenuItem("轮换配对令牌", "rotate", disabled=not self.can_manage),
            MenuItem("安装 / 修复与系统服务命令", "help"),
            MenuItem("退出控制台", "exit"),
        ]
        while (choice := select_menu(self.app, "目标机安装与维护", items)) is not None:
            if choice == "exit":
                return True
            if choice == "help":
                text_viewer(self.app, "安装与服务运维提示", "\n".join((
                    "查看最近 50 条扫描服务日志",
                    "sudo journalctl -u repo-offline-sync-scan.service -n 50 --no-pager",
                    "",
                    "查看本次开机的启动扫描日志",
                    "sudo journalctl -b -u repo-offline-sync-boot.service --no-pager",
                    "",
                    "查看两个服务的当前状态",
                    "systemctl status repo-offline-sync-boot.service repo-offline-sync-scan.service --no-pager",
                    "",
                    "如需修复安装，请在工具目录运行 sudo ./install_target.sh 并选择修复。",
                )))
            elif confirm_dialog(self.app, "轮换配对令牌？使用旧令牌打包的更新将被拒绝。") and confirm_dialog(
                self.app, "确认轮换？随后需要重新导出配对文件并同步开发机 Profile。",
            ):
                run_with_pause(self.app, "轮换配对令牌", self.rotate_pairing)
        return False

    def rotate_pairing(self) -> None:
        from repo_offline_sync.scan_target import _lock

        with _lock():
            _config_file(self.config_path)
            installer.rotate_token(show_credentials=False)
        print("令牌已轮换。请在目标机重新导出配对文件，在开发机 Profile 中导入，再重新打包。")

    def run(self) -> int:
        panels = [
            ("状态总览与只读诊断", self.doctor_panel),
            ("更新历史与自定义动作日志", self.history_panel),
            ("配对信息与导出", self.pairing_panel),
            ("手动扫描介质更新", self.scan_panel),
            ("目标机安装与维护", self.maintenance_panel),
            ("查看回执统计摘要", self.receipt_analytics_panel),
            (_MEDIA_VERIFY_TITLE, self.verify_media_panel),
        ]
        items = [
            MenuItem(title, index, disabled=index == 3 and not self.can_manage)
            for index, (title, _) in enumerate(panels)
        ]
        items.append(MenuItem("退出", len(panels)))
        position = 0
        while True:
            self.app.status = self.overview()
            choice = select_menu(self.app, "目标机控制台", items, default=position)
            if choice is None or choice == len(panels):
                return 0
            position = choice
            self.app.status = ()
            title, panel = panels[choice]
            try:
                if panel():
                    return 0
            except _ERRORS as exc:
                show_message(self.app, title, str(exc), status="FAIL")


def main(argv: list[str] | None = None) -> int:
    """Open the target TUI or use its numbered menus on a non-TTY."""
    parser = argparse.ArgumentParser(description="Repo Offline Sync 目标机控制台")
    parser.parse_args(argv)
    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    sandbox = any(os.environ.get(key) for key in ("REPO_OFFLINE_SYNC_TARGET_CONFIG", "REPO_OFFLINE_SYNC_STATE"))
    if not is_root and not sandbox:
        print(_ROOT_HINT, file=sys.stderr)
        return 2
    try:
        return TargetConsole(can_manage=is_root).run()
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
