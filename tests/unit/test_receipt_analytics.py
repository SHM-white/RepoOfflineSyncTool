"""Tests for media receipt statistics and CLI output."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from repo_offline_sync import cli
from repo_offline_sync.media import media_root
from repo_offline_sync.receipt_analytics import analyze_media_receipts, analyze_receipts


def _action(phase: str, name: str, status: str, **timing: Any) -> dict[str, Any]:
    return {"phase": phase, "name": name, "status": status, **timing}


class ReceiptAnalyticsTests(unittest.TestCase):
    def test_empty_receipts(self) -> None:
        self.assertEqual(analyze_receipts([]).to_dict(), {
            "total": 0,
            "succeeded": 0,
            "failed": 0,
            "rolled_back": 0,
            "other": 0,
            "success_rate_pct": 0.0,
            "action_stats": [],
            "flaky_actions": [],
            "timeline": [],
        })

    def test_mixed_receipts(self) -> None:
        report = analyze_receipts(iter([
            {
                "package_id": "pkg-rollback", "finished_at": 30, "status": "failed-rolled-back",
                "actions_report": [
                    _action("pre_deploy", "check", "failed", elapsed_s=5),
                    _action("post_deploy", "restart", "failed", duration_s=float("nan"), elapsed_s=6),
                    _action("post_rollback", "cleanup", "failed", duration_ms=1250),
                ],
            },
            {
                "package_id": "pkg-success", "finished_at": 2, "status": "success",
                "generation": 1, "target_id": "target-a",
                "actions_report": [
                    _action("pre_deploy", "check", "success", duration_s=1, elapsed_s=99),
                    _action("pre_deploy", "prepare", "success"),
                ],
            },
            {"package_id": "pkg-other", "finished_at": 40, "status": "unknown"},
            {
                "package_id": "pkg-failed", "finished_at": 10, "status": "failed",
                "actions_report": [
                    _action("pre_deploy", "check", "failed", duration_s=3),
                    _action("post_deploy", "check", "failed", duration_s=float("inf"), elapsed_s=True),
                    _action("post_deploy", "restart", "failed", elapsed_s=2),
                    _action("post_deploy", "verify", "failed", duration_s="1"),
                ],
            },
        ]))

        self.assertEqual((report.total, report.succeeded, report.failed, report.rolled_back, report.other), (4, 1, 1, 1, 1))
        self.assertEqual(report.success_rate_pct, 25.0)
        check = report.action_stats["pre_deploy", "check"]
        self.assertEqual((check.runs, check.failures), (3, 2))
        self.assertAlmostEqual(check.failure_rate_pct, 100 * 2 / 3)
        self.assertEqual(check.p50_duration_s, 3.0)
        self.assertAlmostEqual(check.p95_duration_s, 4.8)
        self.assertEqual(check.max_duration_s, 5.0)
        self.assertEqual(report.action_stats["post_deploy", "restart"].p50_duration_s, 4.0)
        self.assertIsNone(report.action_stats["post_deploy", "check"].max_duration_s)
        self.assertIsNone(report.action_stats["post_deploy", "verify"].p50_duration_s)
        self.assertEqual(report.action_stats["post_rollback", "cleanup"].p95_duration_s, 1.25)
        self.assertEqual([(action.phase, action.name) for action in report.flaky_actions], [
            ("post_deploy", "restart"),
            ("post_deploy", "check"),
            ("post_deploy", "verify"),
            ("post_rollback", "cleanup"),
            ("pre_deploy", "check"),
        ])
        self.assertEqual([entry["finished_at"] for entry in report.timeline], [2, 10, 30, 40])
        self.assertEqual(report.timeline[0], {
            "package_id": "pkg-success", "generation": 1, "target_id": "target-a", "status": "success", "finished_at": 2,
        })

    def test_analyze_media_and_cli_json(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            mountpoint = Path(directory)
            results = media_root(mountpoint) / "results"
            results.mkdir(parents=True)
            receipt = {
                "schema": "result-v1", "status": "no-op", "package_id": "pkg-a", "finished_at": 123,
                "actions_report": [_action("pre_deploy", "check", "success", duration_s=2)],
            }
            (results / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
            (results / "wrong-schema.json").write_text('{"schema": "media-v1"}', encoding="utf-8")
            (results / "invalid.json").write_text("{", encoding="utf-8")

            report = analyze_media_receipts(mountpoint)
            self.assertEqual((report.total, report.succeeded, report.success_rate_pct), (1, 1, 100.0))
            self.assertEqual(report.timeline[0]["package_id"], "pkg-a")
            self.assertEqual(report.action_stats["pre_deploy", "check"].max_duration_s, 2.0)

            output = io.StringIO()
            with redirect_stdout(output):
                exit_code = cli.main(["media", "stats", str(mountpoint), "--json"])
            self.assertEqual(exit_code, 0)
            self.assertEqual(json.loads(output.getvalue()), report.to_dict())
