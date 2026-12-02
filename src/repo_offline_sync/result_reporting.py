"""Shared result and transaction display helpers for target and host commands."""

from __future__ import annotations

from typing import Any

TERMINAL_TRANSACTION_PHASES = frozenset({
    "committed", "no-op", "rolled-back", "failed-preserved", "rejected", "recovery-failed",
})


def action_reports(result: dict[str, Any]) -> list[dict[str, Any]]:
    """Return action entries when present in a result-v1 receipt."""
    raw = result.get("actions_report")
    return [entry for entry in raw if isinstance(entry, dict)] if isinstance(raw, list) else []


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
    label = f"{one_line(action.get('phase'))}/{one_line(action.get('name'))}"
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
