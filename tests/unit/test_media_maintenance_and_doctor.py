"""Exercise media pruning and the packaging host's JSON diagnostics."""

from __future__ import annotations

import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from repo_offline_sync import doctor_host
from repo_offline_sync.cli import main
from repo_offline_sync.configuration import default_profile, repository_identity
from repo_offline_sync.core import SyncError, atomic_json, hash_file, run
from repo_offline_sync.media import inventory, media_publication_lock, media_root
from repo_offline_sync.media_maintenance import prune_media


MEDIA_ID = "test-media"


def _build_media(mount: Path) -> Path:
    root = media_root(mount)
    root.mkdir(parents=True)
    for name in ("inbox", "results", "staging"):
        (root / name).mkdir()
    atomic_json(root / "media.json", {
        "schema": "media-v1", "media_id": MEDIA_ID, "filesystem": "unknown",
    })
    return root


def _write_package(
    root: Path, repo_id: str, generation: int, *, ready: bool = True, profile: dict[str, object] | None = None,
) -> Path:
    package_id = f"{repo_id}-{generation}"
    package = root / "inbox" / f"pkg-{package_id}"
    package.mkdir()
    manifest = package / "manifest.json"
    atomic_json(manifest, {
        **(profile or {}),
        "schema": "manifest-v1",
        "package_id": package_id,
        "media_id": MEDIA_ID,
        "root_repo_id": repo_id,
        "generation": generation,
    })
    if ready:
        atomic_json(package / "READY.json", {
            "schema": "ready-v1",
            "package_id": package_id,
            "media_id": MEDIA_ID,
            "manifest_sha256": hash_file(manifest)["sha256"],
            "artifacts": inventory(package),
        })
    return package


def _write_receipt(root: Path, number: int, package: Path, finished_at: int) -> Path:
    path = root / "results" / f"res-{number}.json"
    atomic_json(path, {
        "schema": "result-v1",
        "package_id": package.name.removeprefix("pkg-"),
        "transaction_id": f"tx-{number}",
        "status": "success",
        "finished_at": finished_at,
    })
    return path


class MediaMaintenancePruneTests(unittest.TestCase):
    def setUp(self) -> None:
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.mount = Path(workspace.name).resolve() / "media"
        self.root = _build_media(self.mount)

    def _snapshot(self) -> dict[Path, bytes | None]:
        return {
            path: None if path.is_dir() else path.read_bytes()
            for path in self.root.rglob("*")
        }

    def test_dry_run_preview_and_confirmed_prune(self) -> None:
        repo_a = [_write_package(self.root, "repoA", generation) for generation in range(1, 5)]
        for generation in range(1, 3):
            _write_package(self.root, "repoB", generation)
        receipts = {
            finished_at: _write_receipt(self.root, number, repo_a[-1], finished_at)
            for number, finished_at in enumerate((500, 100, 400, 200, 300), start=1)
        }
        leftover = self.root / "staging" / "pkg-leftover.partial"
        leftover.mkdir()
        (leftover / "payload").write_bytes(b"incomplete package\n")

        before = self._snapshot()
        removals = {repo_a[0], repo_a[1], receipts[100], receipts[200], leftover}
        options = dict(keep_packages=2, keep_receipts=3, clean_staging=True)
        with redirect_stdout(io.StringIO()):
            preview = prune_media(self.mount, **options, dry_run=True)
        self.assertCountEqual([entry[0] for entry in preview.entries], removals)
        self.assertEqual(self._snapshot(), before)

        with redirect_stdout(io.StringIO()):
            confirmed = prune_media(self.mount, **options, dry_run=False, expected_preview=preview)
        self.assertEqual(confirmed, preview)
        self.assertEqual(self._snapshot(), {
            path: contents for path, contents in before.items()
            if not any(path.is_relative_to(removal) for removal in removals)
        })

    def test_unready_package_protects_latest_ready_generation(self) -> None:
        _write_package(self.root, "repoA", 1)
        _write_package(self.root, "repoA", 2, ready=False)
        before = self._snapshot()

        with redirect_stdout(io.StringIO()):
            result = prune_media(
                self.mount, keep_packages=0, keep_receipts=0, clean_staging=False, dry_run=False,
            )

        self.assertEqual(result.entries, ())
        self.assertEqual(self._snapshot(), before)

    def test_stale_preview_rejected(self) -> None:
        package = _write_package(self.root, "repoA", 1)
        options = dict(keep_packages=0, keep_receipts=0, clean_staging=False)
        with redirect_stdout(io.StringIO()):
            preview = prune_media(self.mount, **options, dry_run=True)
        self.assertCountEqual([entry[0] for entry in preview.entries], [package])

        _write_receipt(self.root, 1, package, finished_at=100)
        before = self._snapshot()
        with redirect_stdout(io.StringIO()), self.assertRaises(SyncError):
            prune_media(self.mount, **options, dry_run=False, expected_preview=preview)
        self.assertEqual(self._snapshot(), before)

    def test_negative_keep_counts_rejected(self) -> None:
        for keep_packages, keep_receipts in ((-1, 0), (0, -1)):
            with self.subTest(keep_packages=keep_packages, keep_receipts=keep_receipts):
                with self.assertRaises(SyncError):
                    prune_media(
                        self.mount, keep_packages=keep_packages, keep_receipts=keep_receipts,
                        clean_staging=False, dry_run=True,
                    )

    @unittest.skipUnless(os.name == "nt", "Windows byte-range locking is required")
    def test_media_marker_can_be_read_during_publication_lock(self) -> None:
        with media_publication_lock(self.mount), (self.root / "media.json").open(encoding="utf-8") as marker:
            self.assertEqual(json.load(marker)["media_id"], MEDIA_ID)


class DoctorHostTests(unittest.TestCase):
    def setUp(self) -> None:
        if shutil.which("git") is None:
            self.skipTest("git is required for host diagnostics")
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        root = Path(workspace.name).resolve()

        git_config = patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})
        git_config.start()
        self.addCleanup(git_config.stop)

        self.repo = root / "repo"
        self.repo.mkdir()
        remote = "https://example.test/repo.git"
        run(["git", "init", "--quiet", "--template="], cwd=self.repo)
        run(["git", "config", "user.name", "Doctor Test"], cwd=self.repo)
        run(["git", "config", "user.email", "doctor@example.test"], cwd=self.repo)
        (self.repo / "README.md").write_bytes(b"# Doctor test\n")
        run(["git", "add", "--", "README.md"], cwd=self.repo)
        run(["git", "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Initial"], cwd=self.repo)
        run(["git", "remote", "add", "origin", remote], cwd=self.repo)

        self.profile = root / "profile.json"
        common = self.repo / ".git"
        profile = default_profile(repository_identity(common, remote), common, remote)
        profile.update(service_user="ubuntu", destination="/home/ubuntu/offline-app")
        atomic_json(self.profile, profile)
        profile_lookup = patch.object(doctor_host, "profile_path", return_value=self.profile)
        profile_lookup.start()
        self.addCleanup(profile_lookup.stop)

        self.media = root / "media"
        media = _build_media(self.media)
        package = _write_package(media, profile["repo_id"], 1, profile=profile)
        self.manifest = package / "manifest.json"
        _write_receipt(media, 1, package, finished_at=100)

    def _diagnose(self, *options: str) -> tuple[int, list[dict[str, object]]]:
        output = io.StringIO()
        with redirect_stdout(output):
            exit_code = main(["doctor", str(self.repo), "--media", str(self.media), "--json", *options])
        return exit_code, json.loads(output.getvalue())["checks"]

    def _assert_check_status(self, checks: list[dict[str, object]], name: str, expected: str) -> None:
        statuses = [check["status"] for check in checks if name in check.values()]
        self.assertEqual(statuses, [expected], f"Unexpected status for {name}: {checks!r}")

    def test_doctor_clean_repo_profile_and_media_passes(self) -> None:
        exit_code, checks = self._diagnose()

        self.assertEqual(exit_code, 0, checks)
        for name in ("repository.worktree", "repository.shallow", "profile", "media.marker", "media.inventory"):
            with self.subTest(check=name):
                self._assert_check_status(checks, name, "OK")

    def test_doctor_dirty_worktree_fails(self) -> None:
        (self.repo / "untracked.txt").write_bytes(b"untracked change\n")

        exit_code, checks = self._diagnose()

        self.assertNotEqual(exit_code, 0, checks)
        self._assert_check_status(checks, "repository.worktree", "FAIL")

    def test_doctor_missing_profile_fails(self) -> None:
        self.profile.unlink()

        exit_code, checks = self._diagnose()

        self.assertNotEqual(exit_code, 0, checks)
        self._assert_check_status(checks, "profile", "FAIL")

    def test_doctor_deep_media_passes(self) -> None:
        exit_code, checks = self._diagnose("--deep-media")

        self.assertEqual(exit_code, 0, checks)
        self._assert_check_status(checks, "media.deep_verify", "OK")

    def test_doctor_deep_media_fails_for_tampered_manifest(self) -> None:
        with self.manifest.open("ab") as manifest:
            manifest.write(b"\n")

        exit_code, checks = self._diagnose("--deep-media")

        self.assertNotEqual(exit_code, 0, checks)
        self._assert_check_status(checks, "media.deep_verify", "FAIL")
