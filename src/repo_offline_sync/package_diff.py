"""Compare offline update packages without modifying them."""

from __future__ import annotations

import json
import stat
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from html import escape
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from repo_offline_sync.core import SyncError, hash_file, load_json

_METADATA_FIELDS = ("package_id", "root_repo_id", "generation", "target_commit", "media_id")
_PROFILE_FIELDS = (
    "target_id", "destination", "service_user", "service_unit", "failure_policy",
    "danger_enabled", "persistent_paths", "actions",
)
_STATUS_LABELS = {"added": "新增", "removed": "移除", "modified": "修改"}


@dataclass(frozen=True)
class ArtifactChange:
    path: str
    status: str
    old_sha256: str | None
    new_sha256: str | None
    old_size: int | None
    new_size: int | None


@dataclass(frozen=True)
class RepoChange:
    repo_id: str
    relative_path: str
    status: str
    old_commit: str | None
    new_commit: str | None
    old_bundles: tuple[str, ...]
    new_bundles: tuple[str, ...]


@dataclass(frozen=True)
class PackageDiffReport:
    package_a: str
    package_b: str
    metadata_changes: dict[str, tuple[Any, Any]]
    repo_changes: tuple[RepoChange, ...]
    artifact_changes: tuple[ArtifactChange, ...]
    profile_changes: dict[str, tuple[Any, Any]]
    identical: bool

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        for field in ("metadata_changes", "profile_changes"):
            result[field] = {key: list(pair) for key, pair in result[field].items()}
        result["repo_changes"] = list(result["repo_changes"])
        for change in result["repo_changes"]:
            change["old_bundles"] = list(change["old_bundles"])
            change["new_bundles"] = list(change["new_bundles"])
        result["artifact_changes"] = list(result["artifact_changes"])
        return result


def _manifest(package: Path) -> dict[str, Any]:
    path = package / "manifest.json"
    try:
        if not package.is_dir():
            raise SyncError(f"更新包目录不存在或不是目录：{package}")
        manifest = load_json(path)
    except FileNotFoundError as exc:
        raise SyncError(f"缺少包清单：{path}") from exc
    except (OSError, ValueError, RecursionError) as exc:
        raise SyncError(f"无法读取包清单 {path}：{exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("schema") != "manifest-v1":
        raise SyncError(f"包清单格式无效：{path}，需要 schema 为 manifest-v1 的 JSON 对象")
    return manifest


def _field_changes(
    old: dict[str, Any], new: dict[str, Any], fields: tuple[str, ...],
) -> dict[str, tuple[Any, Any]]:
    changes = {}
    for field in fields:
        before, after = old.get(field), new.get(field)
        if before != after:
            changes[field] = (before, after)
    return changes


def _repositories(
    package: Path, manifest: dict[str, Any],
) -> dict[tuple[str, str], tuple[str | None, tuple[str, ...]]]:
    rows = manifest.get("repositories", [])
    if not isinstance(rows, list):
        raise SyncError(f"包清单中的 repositories 必须是数组：{package}")

    repositories: dict[tuple[str, str], tuple[str | None, tuple[str, ...]]] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise SyncError(f"包清单中的仓库条目必须是对象：{package}")
        repo_id, relative_path = row.get("repo_id"), row.get("relative_path", "")
        commit = row.get("target_commit") or row.get("commit")
        if not isinstance(repo_id, str) or not isinstance(relative_path, str):
            raise SyncError(f"包清单中的仓库标识或相对路径无效：{package}")
        if commit is not None and not isinstance(commit, str):
            raise SyncError(f"包清单中的仓库提交无效：{package}（{repo_id}）")

        bundles = row.get("bundles")
        if bundles is None:
            # Older manifests can list a bundle directly as a repository entry.
            bundles = [row] if "kind" in row else []
        if not isinstance(bundles, list) or not all(
            isinstance(bundle, dict) and isinstance(bundle.get("kind"), str) for bundle in bundles
        ):
            raise SyncError(f"包清单中的仓库 bundle 条目无效：{package}（{repo_id}）")

        key = (repo_id, relative_path)
        previous_commit, previous_kinds = repositories.get(key, (commit, ()))
        if previous_commit != commit:
            raise SyncError(f"包清单中的重复仓库条目提交不一致：{package}（{repo_id}，{relative_path}）")
        kinds = (*previous_kinds, *(bundle["kind"] for bundle in bundles))
        repositories[key] = (commit, tuple(sorted(kinds)))
    return repositories


def _file_artifacts(package: Path) -> dict[str, tuple[str, int]]:
    artifacts = {}
    directories = [package]
    try:
        while directories:
            for path in directories.pop().iterdir():
                mode = path.lstat().st_mode
                if stat.S_ISDIR(mode):
                    directories.append(path)
                elif stat.S_ISREG(mode) and path.suffix.lower() != ".json":
                    digest = hash_file(path)
                    artifacts[path.relative_to(package).as_posix()] = (digest["sha256"], digest["size"])
    except OSError as exc:
        raise SyncError(f"无法读取更新包文件 {package}：{exc}") from exc
    return artifacts


def _artifacts(package: Path) -> dict[str, tuple[str, int]]:
    ready_path = package / "READY.json"
    try:
        ready = load_json(ready_path)
    except FileNotFoundError:
        return _file_artifacts(package)
    except (OSError, ValueError, RecursionError) as exc:
        raise SyncError(f"无法读取产物清单 {ready_path}：{exc}") from exc

    rows = ready.get("artifacts") if isinstance(ready, dict) else None
    if not isinstance(rows, list):
        raise SyncError(f"产物清单中的 artifacts 必须是数组：{ready_path}")
    artifacts = {}
    for item in rows:
        if not isinstance(item, dict):
            raise SyncError(f"产物清单中的条目必须是对象：{ready_path}")
        path, digest, size = item.get("path"), item.get("sha256"), item.get("size")
        if not isinstance(path, str) or not path or "\\" in path or "\x00" in path:
            raise SyncError(f"产物清单中的相对路径无效：{ready_path}")
        relative = PurePosixPath(path)
        if not relative.parts or relative.is_absolute() or PureWindowsPath(path).drive or ".." in relative.parts:
            raise SyncError(f"产物清单中的相对路径无效：{ready_path}（{path}）")
        if not isinstance(digest, str) or type(size) is not int or size < 0:
            raise SyncError(f"产物清单中的 SHA-256 或大小无效：{ready_path}（{path}）")
        key = relative.as_posix()
        if key in artifacts:
            raise SyncError(f"产物清单中存在重复路径：{ready_path}（{key}）")
        artifacts[key] = (digest, size)
    return artifacts


def _status(old: Any, new: Any) -> str:
    if old is None:
        return "added"
    if new is None:
        return "removed"
    return "modified"


def diff_packages(path_a: Path, path_b: Path) -> PackageDiffReport:
    """Compare manifests and READY inventories, hashing regular non-JSON files when READY is absent."""
    old_manifest, new_manifest = _manifest(path_a), _manifest(path_b)
    metadata_changes = _field_changes(old_manifest, new_manifest, _METADATA_FIELDS)
    profile_changes = _field_changes(old_manifest, new_manifest, _PROFILE_FIELDS)

    old_repos, new_repos = _repositories(path_a, old_manifest), _repositories(path_b, new_manifest)
    repo_changes = []
    for key in sorted(old_repos.keys() | new_repos.keys()):
        old_repo, new_repo = old_repos.get(key), new_repos.get(key)
        if old_repo == new_repo:
            continue
        repo_id, relative_path = key
        old_commit, old_bundles = old_repo if old_repo is not None else (None, ())
        new_commit, new_bundles = new_repo if new_repo is not None else (None, ())
        repo_changes.append(RepoChange(
            repo_id, relative_path, _status(old_repo, new_repo),
            old_commit, new_commit, old_bundles, new_bundles,
        ))

    old_artifacts, new_artifacts = _artifacts(path_a), _artifacts(path_b)
    artifact_changes = []
    for path in sorted(old_artifacts.keys() | new_artifacts.keys()):
        old_artifact, new_artifact = old_artifacts.get(path), new_artifacts.get(path)
        if old_artifact == new_artifact:
            continue
        old_digest, old_size = old_artifact if old_artifact is not None else (None, None)
        new_digest, new_size = new_artifact if new_artifact is not None else (None, None)
        artifact_changes.append(ArtifactChange(
            path, _status(old_artifact, new_artifact), old_digest, new_digest, old_size, new_size,
        ))

    return PackageDiffReport(
        package_a=str(path_a),
        package_b=str(path_b),
        metadata_changes=metadata_changes,
        repo_changes=tuple(repo_changes),
        artifact_changes=tuple(artifact_changes),
        profile_changes=profile_changes,
        identical=not (metadata_changes or profile_changes or repo_changes or artifact_changes),
    )


def format_package_diff_text(report: PackageDiffReport) -> str:
    lines = ["更新包对比", f"  A · {report.package_a}", f"  B · {report.package_b}"]
    if report.identical:
        lines.append("两个更新包一致。")
    else:
        lines.append(
            f"变更 · 元数据 {len(report.metadata_changes)} · 仓库 {len(report.repo_changes)}"
            f" · 产物 {len(report.artifact_changes)} · 部署配置 {len(report.profile_changes)}"
        )
        if report.metadata_changes:
            lines.append(f"  元数据 · {', '.join(report.metadata_changes)}")
        if report.profile_changes:
            lines.append(f"  部署配置 · {', '.join(report.profile_changes)}")
    return "\n".join(lines)


def _markdown_cell(value: Any) -> str:
    if value is None:
        return "—"
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)
    return (
        escape(text, quote=False).replace("\\", "\\\\").replace("|", r"\|")
        .replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")
    )


def _markdown_table(
    title: str, headers: tuple[str, ...], rows: Iterable[tuple[Any, ...]],
) -> list[str]:
    lines = [
        "", f"## {title}", "",
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(["---"] * len(headers)) + " |",
    ]
    lines.extend("| " + " | ".join(map(_markdown_cell, row)) + " |" for row in rows)
    return lines


def format_package_diff_markdown(report: PackageDiffReport) -> str:
    lines = [
        "# 更新包对比", "",
        f"- 更新包 A：{_markdown_cell(report.package_a)}",
        f"- 更新包 B：{_markdown_cell(report.package_b)}",
        "", "两个更新包一致。" if report.identical else "两个更新包存在差异。",
    ]
    fields = ("字段", "更新包 A", "更新包 B")
    lines.extend(_markdown_table(
        "元数据变更", fields, ((key, *pair) for key, pair in report.metadata_changes.items()),
    ))
    lines.extend(_markdown_table(
        "仓库变更", ("仓库 ID", "相对路径", "状态", "旧提交", "新提交", "旧 bundle 类型", "新 bundle 类型"),
        (
            (change.repo_id, change.relative_path, _STATUS_LABELS[change.status], change.old_commit,
             change.new_commit, ", ".join(change.old_bundles), ", ".join(change.new_bundles))
            for change in report.repo_changes
        ),
    ))
    lines.extend(_markdown_table(
        "产物变更", ("相对路径", "状态", "旧 SHA-256", "新 SHA-256", "旧大小（字节）", "新大小（字节）"),
        (
            (change.path, _STATUS_LABELS[change.status], change.old_sha256, change.new_sha256,
             change.old_size, change.new_size)
            for change in report.artifact_changes
        ),
    ))
    lines.extend(_markdown_table(
        "部署配置变更", fields, ((key, *pair) for key, pair in report.profile_changes.items()),
    ))
    return "\n".join(lines) + "\n"
