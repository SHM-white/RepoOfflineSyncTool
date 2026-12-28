"""Integration cases for the read-only media verifier and host CLI."""

from __future__ import annotations

import io
import json
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from repo_offline_sync import cli
from repo_offline_sync.core import atomic_json, hash_file, run
from repo_offline_sync.media import inventory, media_root
from repo_offline_sync.media_verify import verify_media


class MediaVerifyTests(unittest.TestCase):
    def setUp(self) -> None:
        if shutil.which("git") is None:
            self.skipTest("git is required to build a bundle fixture")
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.workspace = Path(workspace.name).resolve()
        self.mount = self.workspace / "media"
        self.root = media_root(self.mount)
        self.package = self.root / "inbox" / "pkg-test-package"
        self.bundle = self.package / "bundles" / "app-full.bundle"

    def _build_media(self, *, corrupt_bundle: bool = False) -> None:
        repo = self.workspace / "repo"
        repo.mkdir()
        run(["git", "init", "--quiet"], cwd=repo)
        run([
            "git", "-c", "user.name=Media Test", "-c", "user.email=media@example.test",
            "-c", "commit.gpgsign=false", "commit", "--quiet", "--allow-empty", "-m", "Initial",
        ], cwd=repo)
        self.bundle.parent.mkdir(parents=True)
        run(["git", "bundle", "create", str(self.bundle), "--all"], cwd=repo)
        if corrupt_bundle:
            self.bundle.write_bytes(b"invalid git bundle\n")

        lfs_dir = self.package / "lfs"
        lfs_dir.mkdir()
        lfs_file = lfs_dir / "object"
        lfs_file.write_bytes(b"test LFS object\n")
        lfs_digest = hash_file(lfs_file)
        oid = lfs_digest["sha256"]
        lfs_file.rename(lfs_dir / oid)

        (self.root / "staging").mkdir()
        atomic_json(self.root / "media.json", {
            "schema": "media-v1", "media_id": "test-media", "filesystem": "unknown",
        })
        bundle_digest = hash_file(self.bundle)
        manifest_path = self.package / "manifest.json"
        atomic_json(manifest_path, {
            "schema": "manifest-v1",
            "package_id": "test-package",
            "media_id": "test-media",
            "root_repo_id": "app",
            "target_id": "test-target",
            "pairing_token": "1" * 32,
            "service_user": "ubuntu",
            "destination": "/home/ubuntu/app",
            "service_unit": "app.service",
            "failure_policy": "rollback",
            "danger_enabled": False,
            "generation": 1,
            "persistent_paths": [],
            "actions": {},
            "repositories": [{
                "repo_id": "app",
                "bundles": [{
                    "kind": "full", "path": "bundles/app-full.bundle",
                    "sha256": bundle_digest["sha256"], "size": bundle_digest["size"],
                }],
            }],
            "lfs": [{"path": f"lfs/{oid}", "oid": oid, "size": lfs_digest["size"]}],
        })
        atomic_json(self.package / "READY.json", {
            "schema": "ready-v1",
            "package_id": "test-package",
            "media_id": "test-media",
            "manifest_sha256": hash_file(manifest_path)["sha256"],
            "artifacts": inventory(self.package),
        })
        atomic_json(self.root / "results" / "res-1.json", {
            "schema": "result-v1", "package_id": "test-package", "transaction_id": "tx-1", "status": "success",
        })

    def _tamper_bundle(self) -> None:
        with self.bundle.open("r+b") as handle:
            first = handle.read(1)
            handle.seek(0)
            handle.write(bytes([first[0] ^ 1]))

    def test_valid_ready_package_passes(self) -> None:
        self._build_media()
        report = verify_media(self.mount)
        self.assertIs(report.ok, True)
        self.assertEqual(report.packages_checked, 1)
        self.assertEqual(report.packages_ready, 1)
        self.assertEqual(report.receipts_checked, 1)

    def test_tampered_bundle_after_ready_fails_inventory(self) -> None:
        self._build_media()
        self._tamper_bundle()
        report = verify_media(self.mount)
        self.assertIs(report.ok, False)
        self.assertIn("INVENTORY_MISMATCH", {finding.code for finding in report.findings})

    def test_corrupt_bundle_with_matching_ready_hashes(self) -> None:
        self._build_media(corrupt_bundle=True)
        report = verify_media(self.mount, check_git_bundles=True)
        self.assertIs(report.ok, False)
        self.assertIn("BUNDLE_CORRUPT", {finding.code for finding in report.findings})
        self.assertIs(verify_media(self.mount, check_git_bundles=False).ok, True)

    def test_missing_ready_warns(self) -> None:
        self._build_media()
        (self.package / "READY.json").unlink()
        report = verify_media(self.mount)
        self.assertIs(report.ok, True)
        self.assertEqual(report.packages_ready, 0)
        self.assertIn(("WARN", "PACKAGE_NOT_READY"), {(finding.severity, finding.code) for finding in report.findings})

    def test_staging_leftover_and_corrupt_receipt_warn(self) -> None:
        self._build_media()
        (self.root / "staging" / "pkg-deadbeef.partial").mkdir()
        (self.root / "results" / "bad.json").write_text("{", encoding="utf-8")
        report = verify_media(self.mount)
        self.assertIs(report.ok, True)
        self.assertEqual(report.staging_leftovers, ("pkg-deadbeef.partial",))
        warnings = {finding.code for finding in report.findings if finding.severity == "WARN"}
        self.assertIn("STAGING_LEFTOVER", warnings)
        self.assertIn("CORRUPT_RECEIPT", warnings)

    def test_cli_verify_json_exit_codes(self) -> None:
        self._build_media()
        argv = ["media", "verify", str(self.mount), "--json"]
        output = io.StringIO()
        with redirect_stdout(output):
            status = cli.main(argv)
        self.assertEqual(status, 0)
        report = json.loads(output.getvalue())
        self.assertIs(report["ok"], True)
        self.assertEqual(report["packages_ready"], 1)

        self._tamper_bundle()
        output = io.StringIO()
        with redirect_stdout(output):
            status = cli.main(argv)
        self.assertEqual(status, 8)
        report = json.loads(output.getvalue())
        self.assertIs(report["ok"], False)
        self.assertIn("INVENTORY_MISMATCH", {finding["code"] for finding in report["findings"]})
