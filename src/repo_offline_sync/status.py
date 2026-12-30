"""Read-only operator status command for an installed target."""

from __future__ import annotations

import argparse
import json
import stat
import sys
from pathlib import Path
from typing import Any

from repo_offline_sync.configuration import load_target_config, pairing_command, pairing_document, target_state_root
from repo_offline_sync.core import SyncError, load_json
from repo_offline_sync.result_reporting import (
    TERMINAL_TRANSACTION_PHASES, action_reports, format_action_report, one_line, root_commit,
)


def _records(directory: Path, schema: str, *, legacy_field: str | None = None) -> list[tuple[float, dict[str, Any]]]:
    records = []
    for path in sorted(directory.glob("*.json")):
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                continue
            value = load_json(path)
        except (OSError, ValueError, RecursionError):
            continue
        if isinstance(value, dict) and (
            value.get("schema") == schema
            or (value.get("schema") is None and legacy_field and isinstance(value.get(legacy_field), str))
        ):
            records.append((info.st_mtime, value))
    return records


def _legacy_status_text(
    target_id: str, root: Path, results: list[tuple[float, dict[str, Any]]],
    transactions: list[tuple[float, dict[str, Any]]], pending: int,
) -> str:
    lines = [f"target_id: {target_id}", f"state_root: {root}"]
    if results:
        _, latest = max(results, key=lambda entry: entry[0])
        lines.append(f"last_status: {latest.get('status')}")
        lines.append(f"last_package: {latest.get('package_id')}")
        lines.append(f"active_release: {latest.get('active_release')}")
    lines.append(f"pending_results: {pending}")
    if transactions:
        lines.append("transactions:")
        legacy = [
            {"id": item.get("transaction_id"), "phase": item.get("phase"), "package": item.get("package_id")}
            for _, item in transactions[-10:]
        ]
        lines.append(json.dumps(legacy, ensure_ascii=False, indent=2))
    return "\n".join(lines)


def _absolute_path(value: Any) -> str | None:
    return value if isinstance(value, str) and Path(value).is_absolute() else None


def _deployments(
    results: list[dict[str, Any]], transactions: list[dict[str, Any]],
) -> list[dict[str, str | None]]:
    # Round 1 receipts omitted destination. The matching transaction has it.
    by_id = {item.get("transaction_id"): item for item in transactions if isinstance(item.get("transaction_id"), str)}
    destinations: dict[str, None] = {}
    recorded_releases: dict[str, str | None] = {}
    legacy_release = None
    for item in results:
        transaction_id = item.get("transaction_id")
        state = by_id.get(transaction_id, {}) if isinstance(transaction_id, str) else {}
        destination = _absolute_path(item.get("destination")) or _absolute_path(state.get("destination"))
        release = _absolute_path(item.get("active_release"))
        successful = item.get("status") in ("success", "no-op")
        if destination:
            destinations[destination] = None
            # An old failed receipt's active_release may point to the failed worktree.
            if successful or "attempted_release" in item:
                recorded_releases.setdefault(destination, release)
        elif successful and legacy_release is None:
            legacy_release = release
    for item in transactions:
        destination = _absolute_path(item.get("destination"))
        if destination:
            destinations[destination] = None
    deployments = []
    for destination in destinations:
        try:
            active = str(Path(destination).resolve(strict=True))
            source = "filesystem"
        except (FileNotFoundError, NotADirectoryError):
            active, source = None, "missing"
        except (OSError, RuntimeError, ValueError):
            active = recorded_releases.get(destination)
            source = "receipt" if active else "unavailable"
        deployments.append({"destination": destination, "active_release": active, "source": source})
    if not deployments and legacy_release:
        deployments.append({"destination": None, "active_release": legacy_release, "source": "receipt"})
    return deployments


def _history_entry(item: dict[str, Any]) -> dict[str, Any]:
    return {
        **{key: item.get(key) for key in ("transaction_id", "package_id", "generation", "status", "finished_at", "message")},
        "commit": root_commit(item),
        "actions_report": action_reports(item),
        "rollback_actions_error": item.get("rollback_actions_error"),
    }


def _status_text(snapshot: dict[str, Any], *, verbose: bool) -> str:
    lines = []
    for key in ("target_id", "state_root", "destination", "active_release", "pending_results"):
        value = one_line(snapshot[key])
        lines.append(f"{key}: {value or '-'}")
    if snapshot["active_release_source"]:
        lines.append(f"active_release_source: {snapshot['active_release_source']}")
    if len(snapshot["deployments"]) > 1:
        lines.append("deployments:")
        for deployment in snapshot["deployments"]:
            destination = one_line(deployment["destination"]) or "-"
            active = one_line(deployment["active_release"]) or "-"
            lines.append(f"  {destination} -> {active} ({deployment['source']})")
    lines.append("history:")
    if not snapshot["history"]:
        lines.append("  none")
    for entry in snapshot["history"]:
        commit = one_line(entry["commit"])[:12] or "-"
        lines.append(f"  {one_line(entry['status'])} · generation={one_line(entry['generation'])} · package={one_line(entry['package_id'])} · commit={commit}")
        for action in entry["actions_report"]:
            if verbose or action.get("status") != "success":
                lines.append(f"    {format_action_report(action, verbose=verbose)}")
        for field in ("message", "rollback_actions_error"):
            detail = one_line(entry[field], tail=True)
            if detail:
                lines.append(f"    {detail}")
    lines.append("unfinished_transactions:")
    if not snapshot["unfinished_transactions"]:
        lines.append("  none")
    for item in snapshot["unfinished_transactions"]:
        lines.append(f"  {one_line(item['transaction_id'])} · {one_line(item['phase'])} · package={one_line(item['package_id'])} · destination={one_line(item['destination']) or '-'}")
    return "\n".join(lines)


def _result_order(entry: tuple[float, dict[str, Any]]) -> tuple[float, float]:
    modified, item = entry
    finished = item.get("finished_at")
    return (finished if type(finished) is int else modified, modified)


def read_receipt_history(root: Path) -> list[dict[str, Any]]:
    """Read all target receipts, newest first, using mtime for older records."""
    results = _records(root / "results", "result-v1", legacy_field="status")
    return [item for _, item in sorted(results, key=_result_order, reverse=True)]


def _pending_count(root: Path) -> int:
    return sum(1 for _ in (root / "pending-results").glob("*/*.json"))


def read_target_snapshot(target_id: str, root: Path, *, history_limit: int = 10) -> dict[str, Any]:
    """Read live deployment paths, recent receipts and unfinished transactions."""
    ordered_results = read_receipt_history(root)
    transactions = _records(root / "transactions", "transaction-v1", legacy_field="phase")
    ordered_transactions = [item for _, item in sorted(transactions, key=lambda entry: entry[0], reverse=True)]
    deployments = _deployments(ordered_results, ordered_transactions)
    primary = next((item for item in deployments if item["active_release"]), deployments[0] if deployments else {})
    return {
        "target_id": target_id,
        "state_root": str(root),
        "destination": primary.get("destination"),
        "active_release": primary.get("active_release"),
        "active_release_source": primary.get("source"),
        "deployments": deployments,
        "pending_results": _pending_count(root),
        "history": [_history_entry(item) for item in ordered_results[:history_limit]],
        "unfinished_transactions": [
            {key: item.get(key) for key in ("transaction_id", "phase", "package_id", "generation", "destination", "updated_at")}
            for item in ordered_transactions
            if str(item.get("phase")) not in TERMINAL_TRANSACTION_PHASES
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Show the installed target's update state.")
    parser.add_argument("-v", "--verbose", action="store_true", help="include successful actions and stdout/stderr summaries")
    parser.add_argument("--history", type=int, metavar="N", help="show the latest N receipts (default: 10 in extended output)")
    parser.add_argument("--json", action="store_true", help="print structured status as JSON")
    parser.add_argument("--json-out", type=Path, metavar="PATH", help="also write structured status JSON")
    parser.add_argument("--md-out", type=Path, metavar="PATH", help="also write a Markdown report")
    parser.add_argument("--pairing", action="store_true", help="show the host pairing command, or pairing JSON with --json")
    args = parser.parse_args(argv)
    if args.history is not None and args.history < 0:
        parser.error("--history must be a non-negative integer")
    if args.pairing and (args.verbose or args.history is not None):
        parser.error("--pairing cannot be combined with --verbose or --history")

    needs_json = args.json or args.json_out is not None
    json_payload = None
    text_output = ""
    try:
        config = load_target_config()
        if args.pairing:
            if needs_json:
                json_payload = pairing_document(config)
            if not args.json:
                text_output = pairing_command(config)
        else:
            target_id = str(config.get("target_id"))
            root = target_state_root()
            extended_output = args.verbose or args.json or args.history is not None
            if extended_output or args.json_out is not None:
                json_payload = read_target_snapshot(target_id, root, history_limit=10 if args.history is None else args.history)
                if extended_output and (not args.json or args.md_out is not None):
                    text_output = _status_text(json_payload, verbose=args.verbose)
            if not extended_output:
                text_output = _legacy_status_text(
                    target_id, root, _records(root / "results", "result-v1"),
                    _records(root / "transactions", "transaction-v1"), _pending_count(root),
                )
        json_text = json.dumps(json_payload, ensure_ascii=True, indent=2) if needs_json else ""
    except (SyncError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return getattr(exc, "exit_code", 8)
    output = json_text if args.json else text_output
    print(output)
    if args.md_out is not None:
        title = "Target pairing" if args.pairing else "Target status"
        report = output if args.pairing else text_output
        body = "\n".join(f"    {line}" for line in report.splitlines())
        try:
            args.md_out.parent.mkdir(parents=True, exist_ok=True)
            args.md_out.write_text(f"# {title}\n\n{body}\n", encoding="utf-8")
        except (OSError, ValueError) as exc:
            print(f"error: could not write Markdown report: {exc}", file=sys.stderr)
    if args.json_out is not None:
        try:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(json_text + "\n", encoding="utf-8")
        except (OSError, ValueError) as exc:
            print(f"error: could not write JSON report: {exc}", file=sys.stderr)
            return 8
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
