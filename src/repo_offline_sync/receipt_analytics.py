"""Read-only statistics for deployment receipts."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from typing import Any

from repo_offline_sync.media import media_mountpoint, receipts
from repo_offline_sync.result_reporting import FAILURE_RECEIPT_STATUSES, action_reports, one_line


@dataclass(frozen=True)
class ActionStats:
    phase: str
    name: str
    runs: int
    failures: int
    failure_rate_pct: float
    p50_duration_s: float | None
    p95_duration_s: float | None
    max_duration_s: float | None


@dataclass(frozen=True)
class ReceiptAnalyticsReport:
    total: int
    succeeded: int
    failed: int
    rolled_back: int
    other: int
    success_rate_pct: float
    action_stats: dict[tuple[str, str], ActionStats]
    flaky_actions: list[ActionStats]
    timeline: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        """Serialize action keys as explicit phase and name fields."""
        return {
            "total": self.total,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "rolled_back": self.rolled_back,
            "other": self.other,
            "success_rate_pct": self.success_rate_pct,
            "action_stats": [asdict(action) for action in self.action_stats.values()],
            "flaky_actions": [asdict(action) for action in self.flaky_actions],
            "timeline": [entry.copy() for entry in self.timeline],
        }


def _duration_seconds(action: dict[str, Any]) -> float | None:
    for field, divisor in (("duration_s", 1), ("elapsed_s", 1), ("duration_ms", 1000)):
        value = action.get(field)
        if type(value) not in (int, float):
            continue
        try:
            duration = value / divisor
        except OverflowError:
            continue
        if isfinite(duration):
            return duration
    return None


def _percentile(durations: list[float], fraction: float) -> float | None:
    """Interpolate between adjacent values in the sorted sample."""
    if not durations:
        return None
    rank = fraction * (len(durations) - 1)
    lower = int(rank)
    upper = min(lower + 1, len(durations) - 1)
    weight = rank - lower
    return (1 - weight) * durations[lower] + weight * durations[upper]


def _finished_at_key(entry: dict[str, Any]) -> tuple[int, int | float | str]:
    value = entry["finished_at"]
    if type(value) is int or (type(value) is float and isfinite(value)):
        return 0, value
    if isinstance(value, str):
        stamp = value[:-1] + "+00:00" if value.endswith("Z") else value
        try:
            date = datetime.fromisoformat(stamp)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            return 0, date.timestamp()
        except (ValueError, OverflowError, OSError):
            return 1, value
    return 2, ""


def analyze_receipts(receipts: Iterable[dict[str, Any]]) -> ReceiptAnalyticsReport:
    """Aggregate result-v1 receipts and in-memory receipts without a schema field."""
    succeeded = failed = rolled_back = 0
    timeline: list[dict[str, Any]] = []
    actions: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for receipt in receipts:
        if receipt.get("schema", "result-v1") != "result-v1":
            continue
        status = receipt.get("status")
        if status in ("success", "no-op"):
            succeeded += 1
        elif status in ("rolled-back", FAILURE_RECEIPT_STATUSES["rolled-back"]):
            rolled_back += 1
        elif status == "failed" or status in FAILURE_RECEIPT_STATUSES.values():
            failed += 1
        timeline.append({
            field: receipt.get(field)
            for field in ("package_id", "generation", "target_id", "status", "finished_at")
        })
        for action in action_reports(receipt):
            phase, name = action.get("phase"), action.get("name")
            if isinstance(phase, str) and isinstance(name, str):
                actions[phase, name].append(action)

    action_stats = {}
    for (phase, name), runs in sorted(actions.items()):
        durations = sorted(duration for action in runs if (duration := _duration_seconds(action)) is not None)
        failures = sum(action.get("status") != "success" for action in runs)
        action_stats[phase, name] = ActionStats(
            phase=phase,
            name=name,
            runs=len(runs),
            failures=failures,
            failure_rate_pct=100 * failures / len(runs),
            p50_duration_s=_percentile(durations, 0.50),
            p95_duration_s=_percentile(durations, 0.95),
            max_duration_s=durations[-1] if durations else None,
        )

    total = len(timeline)
    return ReceiptAnalyticsReport(
        total=total,
        succeeded=succeeded,
        failed=failed,
        rolled_back=rolled_back,
        other=total - succeeded - failed - rolled_back,
        success_rate_pct=100 * succeeded / total if total else 0.0,
        action_stats=action_stats,
        flaky_actions=sorted(
            (action for action in action_stats.values() if action.failures),
            key=lambda action: (-action.failure_rate_pct, -action.failures, action.phase, action.name),
        ),
        timeline=sorted(timeline, key=_finished_at_key),
    )


def analyze_media_receipts(media_path: Path) -> ReceiptAnalyticsReport:
    """Read the receipt history from an existing media mountpoint."""
    return analyze_receipts(receipts(media_mountpoint(media_path)))


def format_receipt_analytics(report: ReceiptAnalyticsReport) -> str:
    lines = [
        "回执统计",
        f"  共 {report.total} 份 · 成功 {report.succeeded}（{report.success_rate_pct:.1f}%）"
        f" · 失败 {report.failed} · 已回滚 {report.rolled_back} · 其他 {report.other}",
    ]
    if report.action_stats:
        lines.append("动作统计（耗时 P50 / P95 / 最大）")
    actions = report.flaky_actions + [action for action in report.action_stats.values() if not action.failures]
    for action in actions:
        durations = " / ".join(
            f"{value:.3g} 秒" if value is not None else "—"
            for value in (action.p50_duration_s, action.p95_duration_s, action.max_duration_s)
        )
        lines.append(
            f"  {one_line(action.phase)}/{one_line(action.name)} · 运行 {action.runs} 次"
            f" · 失败 {action.failures} 次（{action.failure_rate_pct:.1f}%） · {durations}"
        )
    return "\n".join(lines)
