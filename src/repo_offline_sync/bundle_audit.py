"""Read-only audit of bundle and LFS references in an offline package."""

from __future__ import annotations

import re
import stat
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from repo_offline_sync.core import SyncError, load_json
from repo_offline_sync.media_verify import _safe_package_path
from repo_offline_sync.result_reporting import one_line

_SHA256_OID = re.compile(r"[0-9a-fA-F]{64}")
_BASE_FIELDS = ("base_commit", "base", "prerequisites", "prerequisite", "prerequisite_commit")
_READ_ERRORS = (SyncError, OSError, ValueError, RecursionError)


@dataclass(frozen=True)
class AuditFinding:
    severity: str
    scope: str
    code: str
    message: str


@dataclass(frozen=True)
class BundleAuditReport:
    package_path: str
    ok: bool
    repo_count: int
    bundle_count: int
    lfs_count: int
    bundle_bytes: int
    lfs_bytes: int
    findings: tuple[AuditFinding, ...]

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["findings"] = list(result["findings"])
        return result


def _ready_paths(ready: Any) -> set[str]:
    if not isinstance(ready, dict):
        raise SyncError("READY.json 必须是对象")
    paths: set[str] = set()
    for field in ("files", "inventory", "artifacts"):
        inventory = ready.get(field, [])
        if not isinstance(inventory, (dict, list)):
            raise SyncError(f"READY.json 的 {field} 必须是对象或数组")
        for entry in inventory:
            path = entry.get("path") if isinstance(entry, dict) else entry
            if isinstance(path, str):
                relative = PurePosixPath(path).as_posix()
                if relative.startswith(("bundles/", "lfs/")):
                    paths.add(relative)
    return paths


def audit_package_bundles(package_dir: Path) -> BundleAuditReport:
    """Check manifest references and total the sizes of the files present."""
    try:
        manifest = load_json(package_dir / "manifest.json")
    except _READ_ERRORS as exc:
        raise SyncError(f"无法读取 manifest.json：{exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("schema") != "manifest-v1":
        raise SyncError("manifest.json 必须是 manifest-v1 对象")

    findings: list[AuditFinding] = []
    referenced: set[str] = set()
    seen_oids: set[str] = set()
    bundle_count = lfs_count = bundle_bytes = lfs_bytes = 0

    def entries(value: Any, scope: str) -> list[Any]:
        if isinstance(value, list):
            return value
        findings.append(AuditFinding("error", scope, "INVALID_LIST", "清单字段必须是数组"))
        return []

    def artifact_size(item: dict[str, Any], scope: str, missing_code: str) -> int:
        path = _safe_package_path(package_dir, item.get("path"))
        if path is None:
            findings.append(AuditFinding("error", scope, "INVALID_ARTIFACT_PATH", "包内文件路径无效"))
            return 0
        relative = path.relative_to(package_dir).as_posix()
        referenced.add(relative)
        try:
            info = path.stat()
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError as exc:
            findings.append(AuditFinding("error", scope, "UNREADABLE_ARTIFACT", f"无法检查 {relative}：{exc}"))
            return 0
        else:
            if stat.S_ISREG(info.st_mode):
                return info.st_size
        findings.append(AuditFinding("error", scope, missing_code, f"缺少文件 {relative}"))
        return 0

    repositories = entries(manifest.get("repositories", []), "repositories")
    lfs_sources = [("manifest", manifest)]
    for index, repo in enumerate(repositories):
        scope = f"repositories[{index}]"
        if not isinstance(repo, dict):
            findings.append(AuditFinding("error", scope, "INVALID_REPOSITORY", "仓库条目必须是对象"))
            continue
        lfs_sources.append((scope, repo))
        # Older manifests can store a single bundle directly on the repository.
        bundles = entries(repo.get("bundles", [repo] if "path" in repo else []), f"{scope}.bundles")
        bundle_count += len(bundles)
        for bundle_index, bundle in enumerate(bundles):
            label = f"{scope}.bundles[{bundle_index}]"
            if not isinstance(bundle, dict):
                findings.append(AuditFinding("error", label, "INVALID_BUNDLE", "bundle 条目必须是对象"))
                continue
            if bundle.get("kind") == "incremental" and not any(bundle.get(field) for field in _BASE_FIELDS):
                findings.append(AuditFinding("error", label, "MISSING_BUNDLE_BASE", "增量 bundle 缺少前置提交或基线"))
            bundle_bytes += artifact_size(bundle, label, "MISSING_BUNDLE")

    for scope, source in lfs_sources:
        for field in ("lfs", "lfs_objects"):
            objects = entries(source.get(field, []), f"{scope}.{field}")
            lfs_count += len(objects)
            for index, item in enumerate(objects):
                label = f"{scope}.{field}[{index}]"
                if not isinstance(item, dict):
                    findings.append(AuditFinding("error", label, "INVALID_LFS_OBJECT", "LFS 条目必须是对象"))
                    continue
                oid = item.get("oid")
                if not isinstance(oid, str) or not _SHA256_OID.fullmatch(oid):
                    findings.append(AuditFinding("error", label, "INVALID_LFS_OID", "LFS OID 必须是 64 位十六进制 SHA-256"))
                if isinstance(oid, str) and oid:
                    normalized = oid.lower()
                    if normalized in seen_oids:
                        findings.append(AuditFinding("error", label, "DUPLICATE_LFS_OID", f"重复的 LFS OID {oid}"))
                    seen_oids.add(normalized)
                lfs_bytes += artifact_size(item, label, "MISSING_LFS_OBJECT")

    ready_path = package_dir / "READY.json"
    try:
        ready_paths = _ready_paths(load_json(ready_path)) if ready_path.exists() else set()
    except _READ_ERRORS as exc:
        findings.append(AuditFinding("warning", "READY.json", "INVALID_READY", f"无法读取文件清单：{exc}"))
    else:
        for path in sorted(ready_paths - referenced):
            findings.append(AuditFinding("warning", "READY.json", "ORPHAN_ARTIFACT", f"包清单未引用 {path}"))

    return BundleAuditReport(
        package_path=str(package_dir), ok=not any(item.severity == "error" for item in findings),
        repo_count=len(repositories), bundle_count=bundle_count, lfs_count=lfs_count,
        bundle_bytes=bundle_bytes, lfs_bytes=lfs_bytes, findings=tuple(findings),
    )


def format_bundle_audit(report: BundleAuditReport) -> str:
    status = "通过" if report.ok else "失败"
    lines = [
        f"更新包审计{status} · {one_line(report.package_path)} · 仓库 {report.repo_count}"
        f" · bundle {report.bundle_count}（{report.bundle_bytes} 字节）"
        f" · LFS 对象 {report.lfs_count}（{report.lfs_bytes} 字节）",
    ]
    for finding in report.findings:
        severity = "错误" if finding.severity == "error" else "警告"
        lines.append(f"[{severity}] {finding.scope} · {one_line(finding.message)}")
    return "\n".join(lines)
