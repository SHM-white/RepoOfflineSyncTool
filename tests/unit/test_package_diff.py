from __future__ import annotations

import hashlib
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from repo_offline_sync import cli
from repo_offline_sync.core import SyncError
from repo_offline_sync.package_diff import (
    ArtifactChange,
    RepoChange,
    diff_packages,
    format_package_diff_markdown,
    format_package_diff_text,
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class PackageDiffTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def _package(
        self,
        name: str,
        manifest_fields: dict[str, Any] | None = None,
        artifacts: dict[str, bytes] | None = None,
        *,
        ready: bool = True,
    ) -> Path:
        package = self.root / name
        package.mkdir()
        manifest = {
            "schema": "manifest-v1",
            "package_id": "update",
            "root_repo_id": "root",
            "generation": 1,
            "target_commit": "root-old",
            "media_id": "media-one",
            "target_id": "target",
            "destination": "/srv/app",
            "service_user": "app",
            "service_unit": "app.service",
            "failure_policy": "rollback",
            "danger_enabled": False,
            "persistent_paths": ["data"],
            "actions": {},
            "repositories": [],
        }
        manifest.update(manifest_fields or {})
        (package / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        inventory = []
        for relative, data in (artifacts or {}).items():
            path = package / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            inventory.append({"path": relative, "sha256": _sha256(data), "size": len(data)})
        if ready:
            (package / "READY.json").write_text(
                json.dumps({"schema": "ready-v1", "artifacts": inventory}), encoding="utf-8",
            )
        return package

    def test_identical_packages_ignore_bundle_order(self) -> None:
        artifacts = {"bundles/root.bundle": b"identical"}
        root = {"repo_id": "root", "relative_path": ".", "target_commit": "root-old"}
        bundles = [{"kind": "incremental"}, {"kind": "full"}]
        old = self._package("pkg-a", {"repositories": [{**root, "bundles": bundles}]}, artifacts)
        new = self._package("pkg-b", {"repositories": [{**root, "bundles": bundles[::-1]}]}, artifacts)

        report = diff_packages(old, new)

        self.assertTrue(report.identical)
        self.assertEqual(report.metadata_changes, {})
        self.assertEqual(report.profile_changes, {})
        self.assertEqual(report.repo_changes, ())
        self.assertEqual(report.artifact_changes, ())
        self.assertIn("一致", format_package_diff_text(report))

    def test_reports_manifest_and_ready_inventory_changes(self) -> None:
        root = {"repo_id": "root", "relative_path": ".", "target_commit": "root-old"}
        sub = {"repo_id": "sub", "relative_path": "modules/sub"}
        actions = {"post_deploy": [{"name": "检查", "argv": ["check", "one|two"]}]}
        old = self._package(
            "pkg-a",
            {"repositories": [
                {**root, "bundles": [{"kind": "full"}]},
                {**sub, "commit": "sub-old"},
                {"repo_id": "sub", "relative_path": "modules/other", "commit": "other", "kind": "full"},
            ]},
            {"bundles/removed.bundle": b"removed", "bundles/root.bundle": b"old"},
        )
        new = self._package(
            "pkg-b",
            {
                "package_id": "update-v2",
                "generation": 2,
                "media_id": "media-two",
                "destination": "/srv/app-v2",
                "danger_enabled": True,
                "actions": actions,
                "repositories": [
                    {**root, "bundles": [{"kind": "incremental"}]},
                    {**sub, "target_commit": "sub-new"},
                    {"repo_id": "extra", "relative_path": "modules/new", "target_commit": "extra"},
                ],
            },
            {"bundles/root.bundle": b"new bundle", "bundles/added.bundle": b"added"},
        )

        report = diff_packages(old, new)

        self.assertFalse(report.identical)
        self.assertEqual(report.metadata_changes, {
            "package_id": ("update", "update-v2"),
            "generation": (1, 2),
            "media_id": ("media-one", "media-two"),
        })
        self.assertEqual(report.profile_changes, {
            "destination": ("/srv/app", "/srv/app-v2"),
            "danger_enabled": (False, True),
            "actions": ({}, actions),
        })
        self.assertEqual(report.repo_changes, (
            RepoChange("extra", "modules/new", "added", None, "extra", (), ()),
            RepoChange("root", ".", "modified", "root-old", "root-old", ("full",), ("incremental",)),
            RepoChange("sub", "modules/other", "removed", "other", None, ("full",), ()),
            RepoChange("sub", "modules/sub", "modified", "sub-old", "sub-new", (), ()),
        ))
        self.assertEqual(report.artifact_changes, (
            ArtifactChange("bundles/added.bundle", "added", None, _sha256(b"added"), None, 5),
            ArtifactChange("bundles/removed.bundle", "removed", _sha256(b"removed"), None, 7, None),
            ArtifactChange("bundles/root.bundle", "modified", _sha256(b"old"), _sha256(b"new bundle"), 3, 10),
        ))

        summary = format_package_diff_text(report)
        self.assertIn("更新包对比", summary)
        self.assertIn("仓库 4", summary)
        self.assertIn("产物 3", summary)
        markdown = format_package_diff_markdown(report)
        for section in ("元数据变更", "仓库变更", "产物变更", "部署配置变更"):
            self.assertIn(f"## {section}\n\n| ", markdown)
        self.assertIn("| generation | 1 | 2 |", markdown)
        self.assertIn("| root | . | 修改 | root-old | root-old | full | incremental |", markdown)
        self.assertIn(_sha256(b"new bundle"), markdown)
        self.assertIn(r"one\|two", markdown)

        result = report.to_dict()
        self.assertEqual(json.loads(json.dumps(result, ensure_ascii=False)), result)
        self.assertEqual(result["metadata_changes"]["generation"], [1, 2])
        self.assertEqual(result["repo_changes"][1]["old_bundles"], ["full"])
        self.assertEqual(result["repo_changes"][1]["new_bundles"], ["incremental"])
        self.assertIsNone(result["artifact_changes"][0]["old_sha256"])
        self.assertEqual(result["profile_changes"]["actions"], [{}, actions])

    def test_ready_inventory_is_used_when_present(self) -> None:
        old = self._package("pkg-a", artifacts={"bundles/root.bundle": b"original"})
        new = self._package("pkg-b", artifacts={"bundles/root.bundle": b"original"})
        (new / "bundles" / "root.bundle").write_bytes(b"changed on disk")

        self.assertTrue(diff_packages(old, new).identical)

    def test_missing_ready_hashes_non_json_files(self) -> None:
        old = self._package(
            "pkg-a", artifacts={"nested/file.bundle": b"old", "nested/ignored.json": b"{}"}, ready=False,
        )
        new = self._package("pkg-b", artifacts={"nested/file.bundle": b"new"})

        report = diff_packages(old, new)

        self.assertEqual(report.artifact_changes, (
            ArtifactChange("nested/file.bundle", "modified", _sha256(b"old"), _sha256(b"new"), 3, 3),
        ))
        self.assertFalse(report.identical)
        self.assertFalse((old / "READY.json").exists())

    def test_missing_and_invalid_manifests_raise_sync_error(self) -> None:
        valid = self._package("pkg-valid")
        missing = self.root / "pkg-no-manifest"
        missing.mkdir()
        with self.assertRaisesRegex(SyncError, "缺少包清单.*manifest.json"):
            diff_packages(valid, missing)
        with self.assertRaisesRegex(SyncError, "更新包目录"):
            diff_packages(self.root / "pkg-absent", valid)
        with self.assertRaisesRegex(SyncError, "更新包目录"):
            diff_packages(valid / "manifest.json", valid)

        invalid = self.root / "pkg-invalid"
        invalid.mkdir()
        for content in ("{broken", "[]", '{"schema":"manifest-v2"}'):
            with self.subTest(content=content):
                (invalid / "manifest.json").write_text(content, encoding="utf-8")
                with self.assertRaisesRegex(SyncError, "包清单.*manifest.json"):
                    diff_packages(valid, invalid)

    def test_cli_json_and_markdown_output(self) -> None:
        old = self._package("pkg-a")
        new = self._package("pkg-b", {"generation": 2, "destination": "/srv/应用"})
        markdown_path = self.root / "reports" / "package-diff.md"
        arguments = ["media", "diff", str(old), str(new)]
        stdout = io.StringIO()

        with redirect_stdout(stdout):
            code = cli.main([*arguments, "--json", "--md-out", str(markdown_path)])

        report = diff_packages(old, new)
        self.assertEqual(code, 0)
        self.assertEqual(stdout.getvalue(), json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n")
        self.assertEqual(markdown_path.read_text(encoding="utf-8"), format_package_diff_markdown(report))

        with redirect_stdout(io.StringIO()) as text:
            self.assertEqual(cli.main(["media", "diff", str(old), str(old)]), 0)
        self.assertIn("两个更新包一致", text.getvalue())

    def test_cli_invalid_package_returns_error(self) -> None:
        valid = self._package("pkg-valid")
        with redirect_stderr(io.StringIO()) as stderr:
            code = cli.main(["media", "diff", str(valid), str(self.root / "pkg-absent")])
        self.assertNotEqual(code, 0)
        self.assertIn("更新包目录", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
