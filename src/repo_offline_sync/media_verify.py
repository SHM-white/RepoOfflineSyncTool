"""Read-only pre-deploy checks for update media and its packages."""

from __future__ import annotations

import shutil
import stat
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from repo_offline_sync import core
from repo_offline_sync.core import SyncError, hash_file, load_json
from repo_offline_sync.media import (
    local_media_entry, media_mountpoint, media_root, read_operational_marker, verify_ready_package,
)
from repo_offline_sync.profile_validation import is_portable_id, profile_errors
from repo_offline_sync.result_reporting import one_line

_READ_ERRORS = (SyncError, OSError, ValueError, RecursionError)


@dataclass(frozen=True)
class VerificationFinding:
    severity: str
    scope: str
    code: str
    message: str


@dataclass(frozen=True)
class MediaVerificationReport:
    mountpoint: str
    media_id: str | None
    filesystem: str
    ok: bool
    packages_checked: int
    packages_ready: int
    receipts_checked: int
    staging_leftovers: tuple[str, ...]
    findings: tuple[VerificationFinding, ...]

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["staging_leftovers"] = list(self.staging_leftovers)
        result["findings"] = list(result["findings"])
        return result


def _safe_package_path(package_dir: Path, raw_rel: Any) -> Path | None:
    if not isinstance(raw_rel, str) or not raw_rel or "\\" in raw_rel or "\x00" in raw_rel:
        return None
    relative = PurePosixPath(raw_rel)
    if relative.is_absolute() or PureWindowsPath(raw_rel).drive or ".." in relative.parts:
        return None
    candidate = package_dir / relative
    try:
        if package_dir.resolve() in candidate.resolve().parents:
            return candidate
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def _validate_manifest_deploy_profile(manifest: dict[str, Any]) -> list[str]:
    fields = (
        "target_id", "pairing_token", "service_user", "destination", "service_unit",
        "failure_policy", "danger_enabled", "generation", "persistent_paths", "actions",
    )
    return profile_errors({
        "schema": "host-profile-v1",
        "identity": "0" * 64,
        "common_git_dir": "<manifest>",
        "remote": "<manifest>",
        "repo_id": manifest["root_repo_id"],
        **{field: manifest[field] for field in fields if field in manifest},
    })


def _check_ready(package_dir: Path, device: int, package_id: str, media_id: str) -> bool:
    try:
        local_media_entry(package_dir / "READY.json", device)
    except FileNotFoundError:
        return False

    # The READY inventory hashes the whole tree. Check its entries before traversing it.
    pending = [package_dir]
    while pending:
        for entry in pending.pop().iterdir():
            directory = stat.S_ISDIR(entry.lstat().st_mode)
            local_media_entry(entry, device, directory=directory)
            if directory:
                pending.append(entry)

    ready = verify_ready_package(package_dir)
    if ready.get("package_id") != package_id or ready.get("media_id") != media_id:
        raise SyncError("READY.json 中的包或介质标识不匹配")
    return True


def _check_artifact(package_dir: Path, device: int, item: Any, digest_field: str) -> Path:
    if not isinstance(item, dict):
        raise SyncError("清单条目必须是对象")
    artifact = _safe_package_path(package_dir, item.get("path"))
    if artifact is None:
        raise SyncError("清单条目中的包内路径无效")
    relative = artifact.relative_to(package_dir)
    for parent in reversed(relative.parents):
        local_media_entry(package_dir / parent, device, directory=True)
    local_media_entry(artifact, device)
    digest = hash_file(artifact)
    size = item.get("size")
    if type(size) is not int or digest["size"] != size or digest["sha256"] != item.get(digest_field):
        raise SyncError(f"大小或 SHA-256 不匹配：{relative.as_posix()}")
    return artifact


def verify_media(path: Path, *, check_git_bundles: bool = True) -> MediaVerificationReport:
    """Check the media layout, package inventory, deployment fields and receipts."""
    mount = path
    try:
        mount = media_mountpoint(path)
        marker = read_operational_marker(mount)
        device = mount.stat().st_dev
    except (OSError, ValueError, RuntimeError) as exc:
        return MediaVerificationReport(
            mountpoint=str(mount), media_id=None, filesystem="unknown", ok=False,
            packages_checked=0, packages_ready=0, receipts_checked=0, staging_leftovers=(),
            findings=(VerificationFinding("FAIL", "media", "INVALID_MARKER", str(exc)),),
        )

    media_id = marker["media_id"]
    root = media_root(mount)
    findings: list[VerificationFinding] = []
    entries: dict[str, list[Path]] = {}
    for name, pattern in (("inbox", "pkg-*"), ("results", "*.json"), ("staging", "pkg-*.partial")):
        directory = root / name
        try:
            local_media_entry(directory, device, directory=True)
            entries[name] = sorted(entry for entry in directory.iterdir() if entry.match(pattern))
        except FileNotFoundError:
            continue
        except (SyncError, OSError) as exc:
            findings.append(VerificationFinding("FAIL", name, "INVALID_LAYOUT", str(exc)))

    staging_leftovers = tuple(entry.name for entry in entries.get("staging", []))
    for name in staging_leftovers:
        findings.append(VerificationFinding("WARN", "staging", "STAGING_LEFTOVER", f"残留暂存项：{name}"))

    packages_checked = packages_ready = receipts_checked = 0
    git_available = check_git_bundles and shutil.which("git") is not None
    for package_dir in entries.get("inbox", []):
        scope = f"inbox/{package_dir.name}"
        try:
            if stat.S_ISREG(package_dir.lstat().st_mode):
                continue
            local_media_entry(package_dir, device, directory=True)
        except (SyncError, OSError) as exc:
            findings.append(VerificationFinding("FAIL", scope, "INVALID_LAYOUT", str(exc)))
            continue

        packages_checked += 1
        package_id = package_dir.name.removeprefix("pkg-")
        manifest_path = package_dir / "manifest.json"
        try:
            local_media_entry(manifest_path, device)
            manifest = load_json(manifest_path)
            if not isinstance(manifest, dict) or manifest.get("schema") != "manifest-v1":
                raise SyncError("manifest.json 格式无效")
            generation = manifest.get("generation")
            if (
                manifest.get("package_id") != package_id or manifest.get("media_id") != media_id
                or type(generation) is not int or generation < 1
                or not is_portable_id(manifest.get("root_repo_id"))
            ):
                raise SyncError("包清单中的包、介质、代数或根仓库标识无效")
        except _READ_ERRORS as exc:
            findings.append(VerificationFinding("FAIL", scope, "INVALID_MANIFEST", str(exc)))
            continue

        pkg_failed = is_ready = False
        try:
            is_ready = _check_ready(package_dir, device, package_id, media_id)
        except _READ_ERRORS as exc:
            findings.append(VerificationFinding("FAIL", scope, "INVENTORY_MISMATCH", str(exc)))
            pkg_failed = True
        else:
            if is_ready:
                packages_ready += 1
            else:
                findings.append(VerificationFinding("WARN", scope, "PACKAGE_NOT_READY", "缺少 READY.json"))

        errors = _validate_manifest_deploy_profile(manifest)
        if errors:
            findings.append(VerificationFinding("FAIL", scope, "INVALID_PROFILE_IN_MANIFEST", "；".join(errors)))
            pkg_failed = True

        for field, digest_field, code in (
            ("repositories", "sha256", "BUNDLE_HASH_MISMATCH"),
            ("lfs", "oid", "LFS_OBJECT_MISMATCH"),
        ):
            artifacts = manifest.get(field, [])
            if not isinstance(artifacts, list):
                findings.append(VerificationFinding("FAIL", scope, code, f"{field} 必须是数组"))
                pkg_failed = True
                continue
            artifact_items = []
            for index, item in enumerate(artifacts):
                label = f"{field}[{index}]"
                if field == "repositories" and isinstance(item, dict) and "bundles" in item:
                    bundles = item["bundles"]
                    if not isinstance(bundles, list):
                        findings.append(VerificationFinding("FAIL", scope, code, f"{label}.bundles 必须是数组"))
                        pkg_failed = True
                        continue
                    artifact_items.extend((f"{label}.bundles[{i}]", bundle) for i, bundle in enumerate(bundles))
                else:
                    artifact_items.append((label, item))
            for label, item in artifact_items:
                try:
                    artifact = _check_artifact(package_dir, device, item, digest_field)
                except _READ_ERRORS as exc:
                    findings.append(VerificationFinding("FAIL", scope, code, f"{label}：{exc}"))
                    pkg_failed = True
                    continue
                if git_available and field == "repositories":
                    try:
                        result = core.run(["git", "bundle", "list-heads", str(artifact)], check=False)
                        if result.returncode != 0 or not result.stdout.strip():
                            raise SyncError(one_line(result.stderr) or "无法读取 Git bundle 引用")
                    except (SyncError, OSError, ValueError) as exc:
                        bundle = artifact.relative_to(package_dir).as_posix()
                        findings.append(VerificationFinding("FAIL", scope, "BUNDLE_CORRUPT", f"{bundle}：{exc}"))
                        pkg_failed = True

        if is_ready and not pkg_failed:
            findings.append(VerificationFinding("OK", scope, "PACKAGE_OK", "更新包校验通过"))

    for receipt_path in entries.get("results", []):
        scope = f"results/{receipt_path.name}"
        try:
            local_media_entry(receipt_path, device)
            receipt = load_json(receipt_path)
            if (
                not isinstance(receipt, dict) or receipt.get("schema") != "result-v1"
                or not all(isinstance(receipt.get(field), str) for field in ("package_id", "transaction_id", "status"))
            ):
                raise SyncError("回执格式或必填字段无效")
        except _READ_ERRORS as exc:
            findings.append(VerificationFinding("WARN", scope, "CORRUPT_RECEIPT", str(exc)))
            continue
        receipts_checked += 1
        if receipt["status"] not in ("success", "no-op"):
            status = one_line(receipt["status"])
            message = one_line(receipt.get("message"))
            findings.append(VerificationFinding("WARN", scope, "FAILED_RECEIPT", f"回执状态 {status} {message}".rstrip()))

    return MediaVerificationReport(
        mountpoint=str(mount), media_id=media_id, filesystem=str(marker.get("filesystem", "unknown")),
        ok=not any(finding.severity == "FAIL" for finding in findings),
        packages_checked=packages_checked, packages_ready=packages_ready, receipts_checked=receipts_checked,
        staging_leftovers=staging_leftovers, findings=tuple(findings),
    )


def format_verification_report(report: MediaVerificationReport) -> str:
    lines = [
        f"介质深度校验 · {one_line(report.mountpoint)}",
        f"介质 ID {report.media_id or '未知'} · 文件系统 {report.filesystem}",
    ]
    lines.extend(
        f"[{finding.severity}] {one_line(finding.scope)} ({finding.code}): {one_line(finding.message)}"
        for finding in report.findings
    )
    lines.append(
        f"汇总 · 检查更新包 {report.packages_checked} · READY {report.packages_ready}"
        f" · 有效回执 {report.receipts_checked} · 暂存残留 {len(report.staging_leftovers)}"
    )
    return "\n".join(lines)
