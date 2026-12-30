"""Read media inventory metadata and prune explicitly selected entries."""

from __future__ import annotations

import os
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from repo_offline_sync.core import SyncError, hash_file, load_json
from repo_offline_sync.media import (
    local_media_entry, media_mountpoint, media_publication_lock, media_root, read_operational_marker,
)
from repo_offline_sync.profile_validation import is_portable_id


@dataclass(frozen=True)
class PrunePreview:
    mount: Path
    media_id: str
    marker_identity: tuple[int, int, int, int]
    entries: tuple[tuple[Path, bool, int, tuple[int, int, int, int]], ...]


def format_prune_payload(
    preview: PrunePreview, *, dry_run: bool, keep_packages: int, keep_receipts: int, clean_staging: bool,
) -> dict[str, Any]:
    root = media_root(preview.mount)
    item_count = len(preview.entries)
    directory_count = sum(directory for _, directory, _, _ in preview.entries)
    return {
        "dry_run": dry_run,
        "media_id": preview.media_id,
        "keep_packages": keep_packages,
        "keep_receipts": keep_receipts,
        "clean_staging": clean_staging,
        "item_count": item_count,
        "directory_count": directory_count,
        "file_count": item_count - directory_count,
        "reclaim_bytes": sum(size for _, _, size, _ in preview.entries),
        "items": [
            {"path": path.relative_to(root).as_posix(), "kind": "directory" if directory else "file", "bytes": size}
            for path, directory, size, _ in preview.entries
        ],
    }


def _entry_identity(info: os.stat_result) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


def package_state(package: Path, media_id: str, device: int) -> tuple[str, int, bool]:
    """Read the retention key and verify the READY marker's manifest reference."""
    local_media_entry(package, device, directory=True)
    manifest_path = package / "manifest.json"
    local_media_entry(manifest_path, device)
    manifest = load_json(manifest_path)
    package_id = package.name.removeprefix("pkg-")
    if not isinstance(manifest, dict) or manifest.get("schema") != "manifest-v1":
        raise SyncError("包清单格式无效")
    root, generation = manifest.get("root_repo_id"), manifest.get("generation")
    if (
        not is_portable_id(root) or type(generation) is not int or generation < 1
        or manifest.get("package_id", package_id) != package_id
        or manifest.get("media_id", media_id) != media_id
    ):
        raise SyncError("包清单中的仓库、代数、包或介质标识无效")
    ready_path = package / "READY.json"
    try:
        local_media_entry(ready_path, device)
        ready = load_json(ready_path)
    except (SyncError, OSError, ValueError, RecursionError):
        return root, generation, False
    ready_valid = (
        isinstance(ready, dict)
        and ready.get("schema") == "ready-v1"
        and ready.get("package_id") == package_id
        and ready.get("media_id") == media_id
        and isinstance(ready.get("artifacts"), list)
        and ready.get("manifest_sha256") == hash_file(manifest_path)["sha256"]
    )
    return root, generation, ready_valid


def _package_candidates(
    inbox: Path, media_id: str, device: int, keep: int, notices: list[str],
) -> list[Path]:
    ready_by_repo: dict[str, list[tuple[int, Path]]] = {}
    unready_repos: set[str] = set()
    for path in sorted(inbox.glob("pkg-*")):
        try:
            repo, generation, ready = package_state(path, media_id, device)
        except (SyncError, OSError, ValueError, RecursionError) as exc:
            notices.append(f"保留 {path.name!r}，无法核实清单（{exc}）")
            continue
        if ready:
            ready_by_repo.setdefault(repo, []).append((generation, path))
        else:
            unready_repos.add(repo)
            notices.append(f"保留 {path.name!r}，尚无有效的 READY 标记")
    candidates = []
    for repo, packages in ready_by_repo.items():
        generations = sorted({generation for generation, _ in packages}, reverse=True)
        retained = set(generations[:max(keep, int(repo in unready_repos))])
        candidates.extend(path for generation, path in packages if generation not in retained)
    return candidates


def _receipt_candidates(results: Path, device: int, keep: int, notices: list[str]) -> list[Path]:
    ranked = []
    for path in sorted(results.glob("*.json")):
        try:
            info = local_media_entry(path, device)
            try:
                receipt = load_json(path)
            except (ValueError, RecursionError):
                receipt = None
            finished = receipt.get("finished_at") if isinstance(receipt, dict) else None
            ranked.append((finished if type(finished) is int else info.st_mtime, info.st_mtime, path))
        except (SyncError, OSError) as exc:
            notices.append(f"保留 {path.name!r}，无法核实回执文件（{exc}）")
    return [path for _, _, path in sorted(ranked, reverse=True)[keep:]]


def _tree_size(path: Path, device: int, *, directory: bool) -> tuple[int, os.stat_result]:
    info = local_media_entry(path, device, directory=directory)
    if not directory:
        return info.st_size, info
    size = 0
    pending = [path]
    while pending:
        parent = pending.pop()
        local_media_entry(parent, device, directory=True)
        for child in parent.iterdir():
            if stat.S_ISDIR(child.lstat().st_mode):
                local_media_entry(child, device, directory=True)
                pending.append(child)
            else:
                size += local_media_entry(child, device).st_size
    return size, info


def _unchanged(path: Path, before: os.stat_result, *, directory: bool, contents: bool = False) -> None:
    observed = local_media_entry(path, before.st_dev, directory=directory)
    if not os.path.samestat(before, observed) or (
        contents and (before.st_mtime_ns, before.st_size) != (observed.st_mtime_ns, observed.st_size)
    ):
        raise SyncError(f"路径在清理期间发生变化，请重新预览：{path}", 2)


def _raise_walk_error(error: OSError) -> None:
    raise error


def _delete(path: Path, directory: bool, before: os.stat_result, parent: os.stat_result) -> None:
    if os.name == "nt":
        if directory:
            shutil.rmtree(path)
        else:
            path.unlink()
        return

    # Anchor the operation to the validated parent even if its path is replaced.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent_fd = os.open(path.parent, flags)
    try:
        if not os.path.samestat(parent, os.fstat(parent_fd)):
            raise SyncError(f"清理目录已变化，请重新预览：{path.parent}", 2)
        observed = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        if not os.path.samestat(before, observed):
            raise SyncError(f"清理对象已变化，请重新预览：{path}", 2)
        if not directory:
            os.unlink(path.name, dir_fd=parent_fd)
            return
        directory_fd = os.open(path.name, flags, dir_fd=parent_fd)
        try:
            if not os.path.samestat(before, os.fstat(directory_fd)):
                raise SyncError(f"清理对象已变化，请重新预览：{path}", 2)
            for _, directories, files, fd in os.fwalk(
                ".", topdown=False, onerror=_raise_walk_error, follow_symlinks=False, dir_fd=directory_fd,
            ):
                if os.fstat(fd).st_dev != parent.st_dev:
                    raise SyncError(f"清理时发现跨文件系统的目录：{path}", 2)
                for name in files:
                    os.unlink(name, dir_fd=fd)
                for name in directories:
                    os.rmdir(name, dir_fd=fd)
        finally:
            os.close(directory_fd)
        if not os.path.samestat(before, os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)):
            raise SyncError(f"清理对象已变化，请重新预览：{path}", 2)
        os.rmdir(path.name, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)


def _prune(
    mount: Path, *, keep_packages: int, keep_receipts: int, clean_staging: bool, dry_run: bool,
    expected_preview: PrunePreview | None = None, quiet: bool = False,
) -> PrunePreview:
    marker = read_operational_marker(mount)
    device = mount.stat().st_dev
    root = media_root(mount)
    marker_path = root / "media.json"
    anchors = {root: local_media_entry(root, device, directory=True)}
    marker_info = local_media_entry(marker_path, device)
    inbox, results, staging = (root / name for name in ("inbox", "results", "staging"))
    for path in (inbox, results, staging):
        try:
            anchors[path] = local_media_entry(path, device, directory=True)
        except FileNotFoundError:
            continue

    notices: list[str] = []
    candidates: list[Path] = []
    if inbox in anchors:
        candidates.extend(_package_candidates(inbox, marker["media_id"], device, keep_packages, notices))
    if results in anchors:
        candidates.extend(_receipt_candidates(results, device, keep_receipts, notices))
    if clean_staging and staging in anchors:
        candidates.extend(
            path for path in staging.glob("pkg-*.partial")
            if is_portable_id(path.name.removeprefix("pkg-").removesuffix(".partial"))
        )

    planned = []
    for path in sorted(candidates):
        directory = path.parent != results
        try:
            size, info = _tree_size(path, device, directory=directory)
        except (SyncError, OSError) as exc:
            notices.append(f"保留 {path.relative_to(root).as_posix()!r}，无法安全清理（{exc}）")
            continue
        planned.append((path, directory, size, info))
    preview = PrunePreview(
        mount, marker["media_id"], _entry_identity(marker_info),
        tuple((path, directory, size, _entry_identity(info)) for path, directory, size, info in planned),
    )
    if expected_preview is not None and preview != expected_preview:
        raise SyncError("介质或待清理清单已变化，请重新预览后确认。", 2)
    if not quiet:
        for notice in notices:
            print(f"警告：{notice}")

    action = "待清理" if dry_run else "已清理"
    for path, directory, size, info in planned:
        if not dry_run:
            _unchanged(root, anchors[root], directory=True)
            _unchanged(marker_path, marker_info, directory=False, contents=True)
            _unchanged(path.parent, anchors[path.parent], directory=True)
            _unchanged(path, info, directory=directory, contents=True)
            _delete(path, directory, info, anchors[path.parent])
        if not quiet:
            print(f"{action} {path.relative_to(root).as_posix()!r}（{size} 字节）")
    if not quiet:
        directories = sum(directory for _, directory, _, _ in planned)
        print(f"{action} {len(planned)} 项（目录 {directories}，文件 {len(planned) - directories}），"
              f"预计释放 {sum(item[2] for item in planned)} 字节。")
    return preview


def prune_media(
    path: Path, *, keep_packages: int, keep_receipts: int, clean_staging: bool, dry_run: bool,
    expected_preview: PrunePreview | None = None, quiet: bool = False,
) -> PrunePreview:
    """Preview or prune old entries, optionally requiring a previously confirmed plan."""
    if min(keep_packages, keep_receipts) < 0:
        raise SyncError("保留数量必须是非负整数", 2)
    requested = path.expanduser()
    local_media_entry(requested, requested.lstat().st_dev, directory=True)
    try:
        mount = media_mountpoint(requested)
    except RuntimeError as exc:
        raise SyncError(f"无法解析介质目录：{requested} · {exc}", 2) from exc
    options = dict(
        keep_packages=keep_packages, keep_receipts=keep_receipts, clean_staging=clean_staging, quiet=quiet,
    )
    if dry_run:
        return _prune(mount, **options, dry_run=True)
    read_operational_marker(mount)
    with media_publication_lock(mount):
        return _prune(mount, **options, dry_run=False, expected_preview=expected_preview)
