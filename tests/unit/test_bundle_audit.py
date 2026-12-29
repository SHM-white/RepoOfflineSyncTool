from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from repo_offline_sync import cli
from repo_offline_sync.bundle_audit import audit_package_bundles, format_bundle_audit
from repo_offline_sync.core import SyncError
from repo_offline_sync.deploy_simulator import DeploySimulationReport, format_simulation_report


class BundleAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.package_dir = Path(directory.name)

    def write_file(self, relative: str, content: bytes) -> None:
        path = self.package_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def write_manifest(self, **fields: object) -> None:
        self.write_file("manifest.json", json.dumps({"schema": "manifest-v1", **fields}).encode("utf-8"))

    def test_clean_package_and_report_formats(self) -> None:
        files = {
            "bundles/full.bundle": b"full",
            "bundles/incremental.bundle": b"delta",
            "lfs/first": b"first object",
            "lfs/second": b"second object",
        }
        for path, content in files.items():
            self.write_file(path, content)
        self.write_manifest(
            repositories=[
                {"bundles": [{"kind": "full", "path": "bundles/full.bundle"}]},
                {
                    "bundles": [{
                        "kind": "incremental", "path": "bundles/incremental.bundle", "base_commit": "a" * 40,
                    }],
                    "lfs_objects": [{"oid": "b" * 64, "path": "lfs/second"}],
                },
            ],
            lfs=[{"oid": "a" * 64, "path": "lfs/first"}],
        )
        self.write_file("READY.json", json.dumps({"files": [{"path": path} for path in files]}).encode("utf-8"))

        report = audit_package_bundles(self.package_dir)

        self.assertTrue(report.ok)
        self.assertEqual((report.repo_count, report.bundle_count, report.lfs_count), (2, 2, 2))
        self.assertEqual((report.bundle_bytes, report.lfs_bytes), (9, 25))
        self.assertEqual(report.findings, ())
        self.assertEqual(json.loads(json.dumps(report.to_dict())), report.to_dict())
        self.assertIn("更新包审计通过", format_bundle_audit(report))
        self.assertIn("LFS 对象 2（25 字节）", format_bundle_audit(report))

    def test_missing_bundle_and_bad_lfs_entries(self) -> None:
        for path in ("lfs/first", "lfs/second"):
            self.write_file(path, b"object")
        self.write_manifest(repositories=[
            {
                "bundles": [{"kind": "incremental", "path": "bundles/missing.bundle"}],
                "lfs_objects": [{"oid": "a" * 64, "path": "lfs/first"}],
            },
            {
                "lfs": [
                    {"oid": "A" * 64, "path": "lfs/second"},
                    {"oid": "invalid", "path": "lfs/missing"},
                ],
            },
        ])

        report = audit_package_bundles(self.package_dir)

        self.assertFalse(report.ok)
        self.assertEqual((report.bundle_bytes, report.lfs_bytes), (0, 12))
        findings = json.loads(json.dumps(report.to_dict()))["findings"]
        self.assertEqual({item["severity"] for item in findings}, {"error"})
        self.assertCountEqual([item["code"] for item in findings], [
            "MISSING_BUNDLE", "MISSING_BUNDLE_BASE", "DUPLICATE_LFS_OID", "INVALID_LFS_OID", "MISSING_LFS_OBJECT",
        ])

    def test_ready_orphans_warn_without_failing_package(self) -> None:
        self.write_file("bundles/full.bundle", b"full")
        self.write_manifest(repositories=[{"bundles": [{"kind": "full", "path": "bundles/full.bundle"}]}])
        self.write_file("READY.json", json.dumps({"files": {
            "manifest.json": {}, "bundles/full.bundle": {}, "bundles/extra.bundle": {}, "lfs/extra": {},
        }}).encode("utf-8"))

        report = audit_package_bundles(self.package_dir)

        self.assertTrue(report.ok)
        self.assertEqual((report.lfs_count, report.lfs_bytes), (0, 0))
        self.assertEqual(
            [(item.severity, item.code) for item in report.findings],
            [("warning", "ORPHAN_ARTIFACT")] * 2,
        )
        summary = format_bundle_audit(report)
        self.assertIn("bundles/extra.bundle", summary)
        self.assertIn("lfs/extra", summary)

    def test_manifest_must_be_a_manifest_v1_object(self) -> None:
        for content in (b"[]", b'{"schema":"manifest-v2"}', b"{"):
            with self.subTest(content=content):
                self.write_file("manifest.json", content)
                with self.assertRaises(SyncError):
                    audit_package_bundles(self.package_dir)


class ProfileSimulateCliTests(unittest.TestCase):
    def test_profile_simulate_prints_report_and_defaults_to_current_repo(self) -> None:
        profile = {"schema": "host-profile-v1"}
        report = DeploySimulationReport(True, "/srv/app", "rollback", 0, (), (), (), ())
        output = io.StringIO()
        with (
            patch.object(cli, "existing_profile", return_value=(Path("profile.json"), profile)) as load_profile,
            patch.object(cli, "simulate_deployment", return_value=report) as simulate,
            redirect_stdout(output),
        ):
            self.assertEqual(cli.main(["profile", "simulate"]), 0)

        load_profile.assert_called_once_with(Path("."))
        simulate.assert_called_once_with(profile, fail_phase=None, fail_action=None)
        self.assertEqual(output.getvalue(), format_simulation_report(report) + "\n")

    def test_profile_simulate_prints_json_and_returns_failure(self) -> None:
        profile = {"schema": "host-profile-v1"}
        report = DeploySimulationReport(False, "/srv/app", "rollback", 0, ("模拟失败",), (), (), ())
        output = io.StringIO()
        with (
            patch.object(cli, "existing_profile", return_value=(Path("profile.json"), profile)) as load_profile,
            patch.object(cli, "simulate_deployment", return_value=report) as simulate,
            redirect_stdout(output),
        ):
            self.assertEqual(cli.main([
                "profile", "simulate", "repo", "--fail-phase", "post_activate", "--fail-action", "check", "--json",
            ]), 1)

        load_profile.assert_called_once_with(Path("repo"))
        simulate.assert_called_once_with(profile, fail_phase="post_activate", fail_action="check")
        self.assertEqual(json.loads(output.getvalue()), report.to_dict())
