"""Read-only installation and transaction diagnostics for an Ubuntu target."""

from __future__ import annotations

import argparse
import os
import shutil
import stat
import sys
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from repo_offline_sync.configuration import (
    TARGET_STATE_DIRS, load_target_config, pairing_fields, target_config_path, target_state_root,
)
from repo_offline_sync.core import SyncError, load_json
from repo_offline_sync.diagnostics import Report
from repo_offline_sync.installer import SYSTEMD, SYSTEMD_UNITS, TARGET_TOOLS, UDEV, UDEV_RULE
from repo_offline_sync.receipt_analytics import analyze_receipts
from repo_offline_sync.result_reporting import TERMINAL_TRANSACTION_PHASES


def _config(report: Report) -> None:
    path = target_config_path()
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise SyncError("目标配置必须是普通文件")
    except (SyncError, OSError) as exc:
        report.add("target.config", "FAIL", f"目标配置不可用：{path}", "请检查配置路径或使用安装器修复。", errors=[str(exc)])
        return

    try:
        target_id = pairing_fields(load_target_config(path))["target_id"]
    except (SyncError, OSError, RecursionError) as exc:
        report.add("target.config", "FAIL", f"无法验证目标配置：{path}", "请核对 target-v1 格式和配对字段，必要时用 sudo 读取。", errors=[str(exc)])
    else:
        report.add("target.config", "OK", f"目标配置有效 · target_id={target_id}", path=str(path), target_id=target_id)
    mode = stat.S_IMODE(info.st_mode)
    if mode == 0o600 and info.st_uid == 0:
        report.add("target.config.permissions", "OK", "目标配置由 root 所有，权限为 0600。", mode=f"{mode:04o}", uid=info.st_uid)
    else:
        report.add(
            "target.config.permissions", "FAIL", f"目标配置的所有者或权限异常 · uid={info.st_uid} · mode={mode:04o}",
            "请将配置文件所有者设为 root，权限设为 0600。", mode=f"{mode:04o}", uid=info.st_uid,
        )


def _directory(path: Path) -> None:
    if not stat.S_ISDIR(path.lstat().st_mode) or not os.access(path, os.R_OK | os.X_OK):
        raise SyncError(f"目录类型或读取权限异常：{path}")


def _state_layout(report: Report, root: Path) -> set[str]:
    try:
        _directory(root)
    except (SyncError, OSError) as exc:
        report.add("state.layout", "FAIL", f"状态根目录不可用：{root}", "请核对 REPO_OFFLINE_SYNC_STATE，必要时使用 sudo 或安装器修复。", errors=[str(exc)])
        return set()
    available = set()
    errors = []
    for name in TARGET_STATE_DIRS:
        try:
            _directory(root / name)
        except (SyncError, OSError) as exc:
            errors.append(str(exc))
        else:
            available.add(name)
    if errors:
        report.add("state.layout", "FAIL", f"状态目录不完整：{root}", "请核对路径和权限，必要时使用安装器修复。", errors=errors)
    else:
        report.add("state.layout", "OK", f"状态目录结构完整：{root}", path=str(root))
    return available


def _records(
    directory: Path, schema: str, field: str, *, payloads: list[dict[str, object]] | None = None,
) -> tuple[dict[str, str], list[str]]:
    records = {}
    errors = []
    try:
        for path in sorted(directory.iterdir()):
            if path.suffix != ".json":
                continue
            try:
                if not stat.S_ISREG(path.lstat().st_mode):
                    raise SyncError("记录必须是普通文件")
                value = load_json(path)
                if not isinstance(value, dict) or value.get("schema") not in (schema, None):
                    raise SyncError("记录格式无效")
                state = value.get(field)
                if not isinstance(state, str) or not state.strip():
                    raise SyncError(f"记录缺少 {field}")
                records[path.stem] = state
                if payloads is not None:
                    payloads.append(value)
            except (SyncError, OSError, ValueError, RecursionError) as exc:
                errors.append(f"{path.name} · {exc}")
    except OSError as exc:
        errors.append(str(exc))
    return records, errors


def _transactions(report: Report, directory: Path) -> None:
    records, errors = _records(directory, "transaction-v1", "phase")
    unfinished = {name: phase for name, phase in records.items() if phase not in TERMINAL_TRANSACTION_PHASES}
    recovery_failed = [name for name, phase in records.items() if phase == "recovery-failed"]
    status = "FAIL" if unfinished or errors else "WARN" if recovery_failed else "OK"
    report.add(
        "state.transactions", status,
        f"未完成事务 {len(unfinished)} 项 · 恢复失败 {len(recovery_failed)} 项 · 无法读取的事务记录 {len(errors)} 项",
        "请用 status --json 和扫描服务日志核对事务是否仍在执行，并检查中断或恢复失败的记录。" if status != "OK" else None,
        unfinished=unfinished, recovery_failed=recovery_failed,
        errors=[*(f"{name} · {phase}" for name, phase in unfinished.items()), *errors],
    )


def _receipts(report: Report, directory: Path) -> None:
    payloads: list[dict[str, object]] = []
    records, errors = _records(directory, "result-v1", "status", payloads=payloads)
    failed = {name: status for name, status in records.items() if status not in ("success", "no-op")}
    report.add(
        "state.receipts", "WARN" if failed or errors else "OK",
        f"本地回执 {len(records)} 份 · 失败 {len(failed)} 份 · 无法读取 {len(errors)} 份",
        "请用 status --verbose 检查失败阶段和处理结果。" if failed or errors else None,
        failed=failed, errors=[*(f"{name} · {status}" for name, status in failed.items()), *errors],
    )

    try:
        analytics = analyze_receipts(payloads)
    except (SyncError, OSError, ValueError, RuntimeError, TypeError, OverflowError):
        return
    if not analytics.total:
        return

    message = f"回执健康 · 共 {analytics.total} 份 · 成功率 {analytics.success_rate_pct:.1f}%"
    receipt_details: dict[str, int | float | str] = {
        "total": analytics.total,
        "success_rate_pct": analytics.success_rate_pct,
    }
    if analytics.flaky_actions:
        top_action = analytics.flaky_actions[0]
        action_name = f"{top_action.phase}/{top_action.name}"
        message += f" · 易失败动作 {action_name}"
        receipt_details["top_flaky_action"] = action_name
    report.add("state.receipt_health", "OK", message, **receipt_details)


def _pending_receipts(report: Report, directory: Path) -> None:
    pending = 0
    errors = []
    try:
        for child in sorted(directory.iterdir()):
            try:
                _directory(child)
            except (SyncError, OSError) as exc:
                errors.append(str(exc))
                continue
            records, invalid = _records(child, "result-v1", "status")
            pending += len(records)
            errors.extend(invalid)
    except OSError as exc:
        errors.append(str(exc))
    report.add(
        "state.pending_receipts", "WARN" if pending or errors else "OK",
        f"待回写回执 {pending} 份 · 无法读取 {len(errors)} 项",
        "请核对待回写的回执，并插入相应的可写介质。" if pending or errors else None,
        pending=pending, errors=errors,
    )


def main(argv: list[str] | None = None) -> int:
    """Report the health of an installed target without taking any actions."""
    parser = argparse.ArgumentParser(description="只读诊断 Repo Offline Sync 目标机")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    parser.add_argument("--json-out", type=Path, metavar="PATH", help="另存结构化 JSON 诊断报告")
    parser.add_argument("--md-out", type=Path, metavar="PATH", help="另存 Markdown 诊断报告")
    args = parser.parse_args(argv)
    report = Report("target")
    report.python_runtime()
    _config(report)

    for tool in TARGET_TOOLS:
        path = shutil.which(tool)
        if path:
            report.add(f"tool.{tool}", "OK", f"系统工具可用 · {tool}", path=path)
        else:
            report.add(f"tool.{tool}", "FAIL", f"缺少系统工具 · {tool}", "请安装对应的 Ubuntu 软件包并核对 PATH。")
    for kind, path in [*(("systemd", SYSTEMD / name) for name in SYSTEMD_UNITS), ("udev", UDEV / UDEV_RULE)]:
        try:
            present = stat.S_ISREG(path.stat().st_mode)
        except OSError:
            present = False
        if present:
            report.add(f"{kind}.{path.name}", "OK", f"安装文件存在：{path}", path=str(path))
        else:
            report.add(f"{kind}.{path.name}", "FAIL", f"安装文件不可用：{path}", "请使用安装器修复目标机。")

    root = target_state_root()
    available = _state_layout(report, root)
    for name, check in (("transactions", _transactions), ("results", _receipts), ("pending-results", _pending_receipts)):
        if name in available:
            check(report, root / name)
    exit_code = report.print(json_output=args.json, md_out=args.md_out)
    if args.json_out is not None:
        json_report = StringIO()
        with redirect_stdout(json_report):
            report.print(json_output=True)
        try:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(json_report.getvalue(), encoding="utf-8")
        except (OSError, ValueError) as exc:
            print(f"无法写入 JSON 报告：{exc}", file=sys.stderr)
            return 8
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
