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


def _legacy_status(
    target_id: str, root: Path, results: list[tuple[float, dict[str, Any]]],
    transactions: list[tuple[float, dict[str, Any]]], pending: int,
) -> None:
    print(f"target_id: {target_id}")
    print(f"state_root: {root}")
    if results:
        _, latest = max(results, key=lambda entry: entry[0])
        print(f"last_status: {latest.get('status')}")
        print(f"last_package: {latest.get('package_id')}")
        print(f"active_release: {latest.get('active_release')}")
    print(f"pending_results: {pending}")
    if transactions:
        print("transactions:")
        legacy = [
            {"id": item.get("transaction_id"), "phase": item.get("phase"), "package": item.get("package_id")}
            for _, item in transactions[-10:]
        ]
        print(json.dumps(legacy, ensure_ascii=False, indent=2))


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


def _print_status(snapshot: dict[str, Any], *, verbose: bool) -> None:
    for key in ("target_id", "state_root", "destination", "active_release", "pending_results"):
        value = one_line(snapshot[key])
        print(f"{key}: {value or '-'}")
    if snapshot["active_release_source"]:
        print(f"active_release_source: {snapshot['active_release_source']}")
    if len(snapshot["deployments"]) > 1:
        print("deployments:")
        for deployment in snapshot["deployments"]:
            destination = one_line(deployment["destination"]) or "-"
            active = one_line(deployment["active_release"]) or "-"
            print(f"  {destination} -> {active} ({deployment['source']})")
    print("history:")
    if not snapshot["history"]:
        print("  none")
    for entry in snapshot["history"]:
        commit = one_line(entry["commit"])[:12] or "-"
        print(f"  {one_line(entry['status'])} · generation={one_line(entry['generation'])} · package={one_line(entry['package_id'])} · commit={commit}")
        for action in entry["actions_report"]:
            if verbose or action.get("status") != "success":
                print(f"    {format_action_report(action, verbose=verbose)}")
        for field in ("message", "rollback_actions_error"):
            detail = one_line(entry[field], tail=True)
            if detail:
                print(f"    {detail}")
    print("unfinished_transactions:")
    if not snapshot["unfinished_transactions"]:
        print("  none")
    for item in snapshot["unfinished_transactions"]:
        print(f"  {one_line(item['transaction_id'])} · {one_line(item['phase'])} · package={one_line(item['package_id'])} · destination={one_line(item['destination']) or '-'}")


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
    parser.add_argument("--pairing", action="store_true", help="show the host pairing command, or pairing JSON with --json")
    args = parser.parse_args(argv)
    if args.history is not None and args.history < 0:
        parser.error("--history must be a non-negative integer")
    if args.pairing and (args.verbose or args.history is not None):
        parser.error("--pairing cannot be combined with --verbose or --history")

    try:
        config = load_target_config()
        if args.pairing:
            if args.json:
                print(json.dumps(pairing_document(config), ensure_ascii=True, indent=2))
            else:
                print(pairing_command(config))
            return 0
        target_id = str(config.get("target_id"))
        root = target_state_root()
        if not (args.verbose or args.json or args.history is not None):
            _legacy_status(
                target_id, root, _records(root / "results", "result-v1"),
                _records(root / "transactions", "transaction-v1"), _pending_count(root),
            )
            return 0
        snapshot = read_target_snapshot(target_id, root, history_limit=10 if args.history is None else args.history)
    except (SyncError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return getattr(exc, "exit_code", 8)
    if args.json:
        print(json.dumps(snapshot, ensure_ascii=True, indent=2))
    else:
        _print_status(snapshot, verbose=args.verbose)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
