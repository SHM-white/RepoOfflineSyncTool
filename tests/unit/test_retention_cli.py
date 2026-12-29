"""Tests for media retention command output and validation."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from repo_offline_sync import cli
from repo_offline_sync.media import media_root


class RetentionCliTests(unittest.TestCase):
    def test_text_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            mountpoint = Path(directory)
            package = media_root(mountpoint) / "inbox" / "pkg-demo-1"
            package.mkdir(parents=True)
            (package / "payload").write_bytes(b"update")

            output = io.StringIO()
            with redirect_stdout(output):
                exit_code = cli.main(["media", "retention", str(mountpoint), "--budget-mb", "1"])

        self.assertEqual(exit_code, 0)
        self.assertIn("介质可用预算 891289 字节（预留 15%）", output.getvalue())
        self.assertIn("建议使用 --keep-packages 5", output.getvalue())

    def test_json_output(self) -> None:
        budget_mb = 1.5
        with tempfile.TemporaryDirectory() as directory:
            output = io.StringIO()
            with redirect_stdout(output):
                exit_code = cli.main([
                    "media", "retention", directory, "--budget-mb", str(budget_mb), "--reserve-pct", "25", "--json",
                ])

        self.assertEqual(exit_code, 0)
        report = json.loads(output.getvalue())
        expected_keys = {
            "total_budget_bytes", "usable_budget_bytes", "inbox_bytes", "results_bytes", "staging_bytes",
            "used_bytes", "free_bytes", "bytes_by_repo", "recommended_keep_packages",
        }
        self.assertLessEqual(expected_keys, report.keys())
        self.assertEqual(report["total_budget_bytes"], int(budget_mb * 1024 * 1024))
        self.assertEqual(report["usable_budget_bytes"], int(budget_mb * 1024 * 1024 * 0.75))

    def test_invalid_budget(self) -> None:
        cases = (
            ("-1", "必须为非负有限数值"),
            ("nan", "必须为非负有限数值"),
            ("inf", "必须为非负有限数值"),
            ("1e308", "超出可计算范围"),
        )
        with tempfile.TemporaryDirectory() as directory:
            for budget_mb, message in cases:
                with self.subTest(budget_mb=budget_mb):
                    errors = io.StringIO()
                    with redirect_stderr(errors):
                        exit_code = cli.main(["media", "retention", directory, "--budget-mb", budget_mb])
                    self.assertEqual(exit_code, 2)
                    self.assertEqual(errors.getvalue().strip(), f"错误：--budget-mb {message}")

    def test_invalid_reserve(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            for reserve_pct in ("-5", "101", "nan", "inf"):
                with self.subTest(reserve_pct=reserve_pct):
                    errors = io.StringIO()
                    with redirect_stderr(errors):
                        exit_code = cli.main([
                            "media", "retention", directory, "--budget-mb", "1", "--reserve-pct", reserve_pct,
                        ])
                    self.assertEqual(exit_code, 2)
                    self.assertEqual(errors.getvalue().strip(), "错误：--reserve-pct 必须在 0 到 100 之间")
