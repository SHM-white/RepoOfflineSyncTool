"""Shared result and transaction display helpers for target and host commands."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from repo_offline_sync.core import load_json


SUCCESS_TRANSACTION_PHASES = ("committed", "no-op")
FAILURE_RECEIPT_STATUSES = {
    "rolled-back": "failed-rolled-back",
    "rejected": "rejected",
    "failed-preserved": "failed-preserved",
    "recovery-failed": "recovery-failed",
}
TERMINAL_TRANSACTION_PHASES = frozenset((*SUCCESS_TRANSACTION_PHASES, *FAILURE_RECEIPT_STATUSES))


def transaction_allows_success(root: Path, transaction_id: str) -> bool:
    """Return False if a transaction file exists and is not committed/no-op."""
    tx_path = root / "transactions" / f"{transaction_id}.json"
    if not tx_path.is_file():
        return True
    try:
        tx = load_json(tx_path)
    except (OSError, ValueError):
        return False
    return isinstance(tx, dict) and tx.get("phase") in SUCCESS_TRANSACTION_PHASES


def successful_generation(result: dict[str, Any]) -> int | None:
    """Read the generation from a successful receipt, including older numeric strings."""
    if result.get("status") not in ("success", "no-op"):
        return None
    value = result.get("generation")
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        try:
            value = int(value)
        except ValueError:
            return None
    return value if type(value) is int and value >= 0 else None


def action_reports(result: dict[str, Any]) -> list[dict[str, Any]]:
    """Return action entries when present in a result-v1 receipt."""
    raw = result.get("actions_report")
    return [entry for entry in raw if isinstance(entry, dict)] if isinstance(raw, list) else []


def root_commit(receipt: dict[str, Any]) -> str | None:
    """Read the attempted root commit, with a fallback for older receipts."""
    commit = receipt.get("target_commit")
    installed, root = receipt.get("installed_repositories"), receipt.get("root_repo_id")
    if not isinstance(commit, str) and isinstance(installed, dict) and isinstance(root, str):
        commit = installed.get(root)
    return commit if isinstance(commit, str) else None


def receipt_details(receipt: dict[str, Any]) -> str:
    """Render a receipt and its complete stored action output tails."""
    lines = [
        f"{key} · {receipt[key]}"
        for key in (
            "package_id", "generation", "target_id", "status", "transaction_id", "finished_at",
            "destination", "active_release", "attempted_release", "message", "error",
            "rollback_actions_error", "recovery_error",
        )
        if receipt.get(key) is not None
    ]
    if commit := root_commit(receipt):
        lines.append(f"根仓库提交 · {commit}")
    reports = action_reports(receipt)
    lines.append(f"\nactions_report · {len(reports)} 项")
    for index, action in enumerate(reports, 1):
        status = action.get("status", "unknown")
        badge = "OK" if status == "success" else "FAIL"
        lines.append(f"\n[{badge}] {index}. {action.get('phase', '?')}/{action.get('name', '?')} · {status}")
        code, duration = action.get("exit_code"), action.get("duration_ms")
        elapsed = f"{duration} ms" if type(duration) is int else "未知"
        lines.append(f"  退出码 {code if code is not None else '未返回'} · 耗时 {elapsed}")
        for key in ("stdout_tail", "stderr_tail", "error"):
            lines.append(f"  {key}\n{action.get(key) or '（无）'}")
    return "\n".join(lines)


def one_line(value: object, limit: int = 240, *, tail: bool = False) -> str:
    """Fit receipt content on one terminal line and escape control characters."""
    if value is None:
        return ""
    line = " ".join(str(value).split())
    line = "".join(ch if ch.isprintable() else ascii(ch)[1:-1] for ch in line)
    if len(line) <= limit:
        return line
    return ("…" + line[-(limit - 1):]) if tail else (line[:limit - 1] + "…")


def format_action_report(action: dict[str, Any], *, verbose: bool = False) -> str:
    """Display one action and a bounded diagnostic summary."""
    phase = one_line(action.get("phase")) or "?"
    name = one_line(action.get("name")) or "?"
    label = f"{phase}/{name}"
    status = one_line(action.get("status")) or "unknown"
    details = [f"exit_code={action['exit_code']}"] if type(action.get("exit_code")) is int else []
    if type(action.get("duration_ms")) is int:
        details.append(f"{action['duration_ms']} ms")
    error = one_line(action.get("error"))
    if error:
        details.append(error)
    for field in ("stderr_tail", "stdout_tail"):
        summary = one_line(action.get(field), tail=True)
        if summary:
            details.append(f"{field}={summary}")
            if not verbose:
                break
    return " · ".join([f"{label} {status}", *details])
