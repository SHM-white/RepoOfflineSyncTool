"""Removable-media layout, discovery, durable publication and verification."""

from __future__ import annotations

import json
import os
import shutil
import stat
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from repo_offline_sync.configuration import target_state_root
from repo_offline_sync.core import (
    SyncError,
    atomic_json,
    canonical_json,
    copy_verified,
    fsync_dir,
    hash_file,
    iter_files,
    load_json,
    run,
)
from repo_offline_sync.profile_validation import is_portable_id

LAYOUT = "offline-update"
_SUPPORTED_FILESYSTEMS = {"ext4", "exfat", "ntfs3", "ntfs-3g"}
_EFI_PARTITION_TYPE = "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"


@dataclass(frozen=True)
class RemovableCandidate:
    """A mounted volume and counts of its READY directories and valid receipts."""

    mountpoint: Path
    label: str
    filesystem: str
    initialized: bool
    media_id: str | None
    ready_packages: int
    receipts: int
    marker_error: str | None = None
    removable: bool = True


@dataclass(frozen=True)
class _MountedVolume:
    mountpoint: Path
    label: str
    filesystem: str
    removable: bool


def filesystem_for(path: Path) -> str:
    if os.name == "nt" or shutil.which("findmnt") is None:
        return "unknown"
    result = run(["findmnt", "-n", "-o", "FSTYPE", "-T", str(path)], check=False)
    raw = result.stdout.strip().lower()
    if raw == "ext4":
        return "ext4"
    if raw == "exfat":
        return "exfat"
    if raw in {"ntfs", "ntfs3", "fuseblk"}:
        return "ntfs3" if raw == "ntfs3" else "ntfs-3g"
    return raw or "unknown"


def media_root(mountpoint: Path) -> Path:
    return mountpoint / LAYOUT


def media_mountpoint(mountpoint: Path) -> Path:
    """Resolve an existing host directory, including a Windows drive root."""
    mountpoint = mountpoint.expanduser().resolve()
    if not mountpoint.is_dir() or (os.name != "nt" and mountpoint == Path("/")):
        raise SyncError(f"invalid media mountpoint: {mountpoint}", 2)
    return mountpoint


def initialize_media(mountpoint: Path, *, explicit: bool = False) -> dict[str, Any]:
    mountpoint = media_mountpoint(mountpoint)
    fs = filesystem_for(mountpoint)
    if fs not in _SUPPORTED_FILESYSTEMS and not (fs == "unknown" and explicit):
        raise SyncError(f"unsupported media filesystem: {fs}", 2)
    root = media_root(mountpoint)
    root.mkdir(parents=True, exist_ok=True)
    for name in ("inbox", "staging", "results"):
        (root / name).mkdir(exist_ok=True)
    marker_path = root / "media.json"
    if marker_path.exists():
        marker = load_json(marker_path)
        if isinstance(marker, dict) and marker.get("schema") == "media-v1":
            return marker
        raise SyncError(f"invalid media marker: {marker_path}")
    marker = {"schema": "media-v1", "media_id": uuid.uuid4().hex, "filesystem": fs}
    atomic_json(marker_path, marker)
    fsync_dir(root)
    return marker


def read_media_marker(mountpoint: Path) -> dict[str, Any]:
    marker_path = media_root(mountpoint) / "media.json"
    try:
        value = load_json(marker_path)
    except (OSError, ValueError) as exc:
        raise SyncError(f"invalid media marker: {marker_path}") from exc
    if not isinstance(value, dict) or value.get("schema") != "media-v1" or not value.get("media_id"):
        raise SyncError(f"invalid media marker: {marker_path}")
    return value


def local_media_entry(path: Path, device: int, *, directory: bool = False) -> os.stat_result:
    """Inspect a regular file or directory without following links or junctions."""
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if not expected(info.st_mode) or reparse or info.st_dev != device:
        raise SyncError(f"路径类型不符、包含链接或跨文件系统：{path}", 2)
    return info


def read_operational_marker(mountpoint: Path) -> dict[str, Any]:
    """Check the layout and marker before performing media maintenance."""
    device = mountpoint.stat().st_dev
    root = media_root(mountpoint)
    local_media_entry(root, device, directory=True)
    local_media_entry(root / "media.json", device)
    try:
        marker = read_media_marker(mountpoint)
    except RecursionError as exc:
        raise SyncError(f"介质标记 JSON 嵌套过深：{root / 'media.json'}", 2) from exc
    filesystem = marker.get("filesystem", "unknown")
    if (
        not is_portable_id(marker["media_id"])
        or not isinstance(filesystem, str)
        or filesystem not in _SUPPORTED_FILESYSTEMS | {"unknown"}
    ):
        raise SyncError(f"介质标记字段无效：{root / 'media.json'}", 2)
    return marker


@contextmanager
def media_publication_lock(mountpoint: Path) -> Iterator[None]:
    """Serialize publishing and pruning using the existing media marker."""
    path = media_root(mountpoint) / "media.json"
    device = mountpoint.stat().st_dev
    local_media_entry(path.parent, device, directory=True)
    info = local_media_entry(path, device)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb", buffering=0) as handle:
        if not os.path.samestat(info, os.fstat(handle.fileno())):
            raise SyncError(f"介质标记已变化，请重试：{path}", 2)
        try:
            if os.name == "nt":
                import msvcrt

                # Lock far past the JSON body so buffered readers (json.load) never overlap the locked byte.
                lock_offset = 0x40000000
                handle.seek(lock_offset, os.SEEK_SET)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise SyncError(f"无法锁定介质，可能正有打包或清理任务：{mountpoint}", 2) from exc
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(lock_offset, os.SEEK_SET)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


@contextmanager
def _windows_no_critical_errors(kernel: Any) -> Iterator[None]:
    from ctypes import POINTER, byref, wintypes

    fail_critical_errors = 0x0001
    if hasattr(kernel, "SetThreadErrorMode"):
        kernel.GetThreadErrorMode.restype = wintypes.DWORD
        set_thread_mode = kernel.SetThreadErrorMode
        set_thread_mode.argtypes = (wintypes.DWORD, POINTER(wintypes.DWORD))
        set_thread_mode.restype = wintypes.BOOL
        previous = wintypes.DWORD()
        if set_thread_mode(kernel.GetThreadErrorMode() | fail_critical_errors, byref(previous)):
            try:
                yield
            finally:
                set_thread_mode(previous.value, None)
            return
    kernel.GetErrorMode.restype = wintypes.UINT
    kernel.SetErrorMode.argtypes = (wintypes.UINT,)
    kernel.SetErrorMode.restype = wintypes.UINT
    previous_mode = kernel.SetErrorMode(kernel.GetErrorMode() | fail_critical_errors)
    try:
        yield
    finally:
        kernel.SetErrorMode(previous_mode)


def _windows_mounted_volumes() -> Iterator[_MountedVolume]:
    import ctypes
    from ctypes import wintypes
    from string import ascii_uppercase

    try:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    except OSError:
        return
    kernel.GetLogicalDrives.argtypes = ()
    kernel.GetLogicalDrives.restype = wintypes.DWORD
    kernel.GetDriveTypeW.argtypes = (wintypes.LPCWSTR,)
    kernel.GetDriveTypeW.restype = wintypes.UINT
    dword_pointer = ctypes.POINTER(wintypes.DWORD)
    kernel.GetVolumeInformationW.argtypes = (
        wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
        dword_pointer, dword_pointer, dword_pointer, wintypes.LPWSTR, wintypes.DWORD,
    )
    kernel.GetVolumeInformationW.restype = wintypes.BOOL
    drive_removable = 2
    system_drive = os.environ.get("SystemDrive") or os.path.splitdrive(os.environ.get("SystemRoot", ""))[0] or "C:"
    with _windows_no_critical_errors(kernel):
        mask = kernel.GetLogicalDrives()
        for bit, letter in enumerate(ascii_uppercase):
            drive = f"{letter}:"
            if not mask & (1 << bit) or drive == system_drive.rstrip("\\/").upper():
                continue
            root = f"{drive}\\"
            label = ctypes.create_unicode_buffer(261)
            filesystem = ctypes.create_unicode_buffer(261)
            try:
                if kernel.GetDriveTypeW(root) != drive_removable:
                    continue
                if not kernel.GetVolumeInformationW(
                    root, label, len(label), None, None, None, filesystem, len(filesystem),
                ):
                    continue
            except OSError:
                continue
            yield _MountedVolume(Path(root), label.value, filesystem.value.lower() or "unknown", True)


def _linux_mounted_volumes() -> Iterator[_MountedVolume]:
    if shutil.which("lsblk") is None:
        return
    try:
        result = run(
            ["lsblk", "--json", "--output", "NAME,FSTYPE,LABEL,MOUNTPOINTS,PARTTYPE,RM,HOTPLUG,TRAN"],
            check=False,
        )
        if result.returncode != 0:
            result = run(
                ["lsblk", "--json", "--output", "NAME,FSTYPE,LABEL,MOUNTPOINTS,PARTTYPE"],
                check=False,
            )
            if result.returncode != 0:
                return
        doc = json.loads(result.stdout)
    except (OSError, SyncError, ValueError):
        return
    if not isinstance(doc, dict):
        return

    def visit(nodes: Any, removable: bool = False) -> Iterator[_MountedVolume]:
        if not isinstance(nodes, list):
            return
        for node in nodes:
            if not isinstance(node, dict):
                continue
            label = str(node.get("label") or "")
            fstype = str(node.get("fstype") or "").lower()
            parttype = str(node.get("parttype") or "").lower()
            portable = removable or any(
                node.get(key) in (True, "1") for key in ("rm", "hotplug")
            ) or node.get("tran") == "usb"
            skip = label.upper() == "VTOYEFI" or fstype == "iso9660" or parttype == _EFI_PARTITION_TYPE
            mounts = node.get("mountpoints")
            if not skip and isinstance(mounts, list):
                for raw in mounts:
                    if isinstance(raw, str) and raw.startswith("/"):
                        yield _MountedVolume(Path(raw), label, fstype or "unknown", portable)
            yield from visit(node.get("children"), portable)

    yield from visit(doc.get("blockdevices"))


def _mounted_volumes() -> Iterator[_MountedVolume]:
    return _windows_mounted_volumes() if os.name == "nt" else _linux_mounted_volumes()


def discover_media() -> list[Path]:
    """Discover mounted partitions with an update-media marker."""
    found: set[Path] = set()
    for volume in _mounted_volumes():
        mount = volume.mountpoint
        try:
            if os.name == "nt":
                read_media_marker(mount)
            elif not (media_root(mount) / "media.json").is_file():
                continue
        except (OSError, SyncError, RecursionError):
            continue
        found.add(mount)
    return sorted(found)


def discover_removable_candidates(*, include_inventory: bool = True) -> list[RemovableCandidate]:
    """List mounted removable and already marked volumes, without writing to them."""
    found: dict[Path, RemovableCandidate] = {}
    for volume in _mounted_volumes():
        mount = volume.mountpoint
        if mount in found or (os.name != "nt" and mount == Path("/")):
            continue
        root = media_root(mount)
        try:
            if not mount.is_dir():
                continue
            marked = (root / "media.json").exists()
            if not (marked or volume.removable):
                continue
        except OSError:
            continue
        media_id = marker_error = None
        ready_count = receipt_count = 0
        if marked:
            try:
                marker = read_operational_marker(mount)
                media_id = marker["media_id"]
            except (OSError, SyncError, RecursionError) as exc:
                marker_error = str(exc)
            if media_id is not None and include_inventory:
                try:
                    ready_count = sum(
                        package.is_dir() and (package / "READY.json").is_file()
                        for package in (root / "inbox").glob("pkg-*")
                    )
                    receipt_count = len(receipts(mount))
                except (OSError, RecursionError):
                    # A device can disappear while its contents are being read.
                    pass
        found[mount] = RemovableCandidate(
            mount, volume.label, volume.filesystem, media_id is not None,
            media_id, ready_count, receipt_count, marker_error, volume.removable,
        )
    return [found[path] for path in sorted(found)]


def inventory(root: Path, *, include_ready: bool = False) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    excluded = () if include_ready else ("READY.json", "READY.tmp")
    for path in iter_files(root, exclude_names=excluded):
        rel = path.relative_to(root).as_posix()
        digest = hash_file(path)
        items.append({"path": rel, **digest})
    return items


def verify_inventory(root: Path, expected: list[dict[str, Any]]) -> None:
    actual = inventory(root)
    if len(actual) != len(expected):
        raise SyncError(f"package inventory mismatch: {root}", 8)
    by_path = {item["path"]: item for item in actual}
    for item in expected:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            raise SyncError(f"invalid package inventory entry: {root}", 8)
        observed = by_path.pop(item["path"], None)
        if observed != item:
            raise SyncError(f"package verification failed: {item.get('path')}", 8)


def publish_package(
    package_dir: Path, mountpoint: Path, package_id: str, *, expected_media_id: str | None = None,
) -> Path:
    with media_publication_lock(mountpoint):
        return _publish_package(package_dir, mountpoint, package_id, expected_media_id=expected_media_id)


def _publish_package(
    package_dir: Path, mountpoint: Path, package_id: str, *, expected_media_id: str | None = None,
) -> Path:
    marker = read_media_marker(mountpoint)
    if expected_media_id is not None and marker["media_id"] != expected_media_id:
        raise SyncError("介质已更换，请重新预览打包计划。", 2)
    root = media_root(mountpoint)
    if expected_media_id is not None:
        device = mountpoint.stat().st_dev
        for directory in (root, root / "inbox", root / "staging"):
            local_media_entry(directory, device, directory=True)
    staging = root / "staging" / f"pkg-{package_id}.partial"
    final = root / "inbox" / f"pkg-{package_id}"
    if final.exists():
        raise SyncError(f"package already exists on media: {package_id}", 8)
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    for source in iter_files(package_dir):
        rel = source.relative_to(package_dir)
        copy_verified(source, staging / rel)
    fsync_dir(staging)
    first_inventory = inventory(staging)
    os.replace(staging, final)
    fsync_dir(final.parent)
    verify_inventory(final, first_inventory)
    manifest = hash_file(final / "manifest.json")
    ready = {
        "schema": "ready-v1",
        "package_id": package_id,
        "media_id": marker["media_id"],
        "manifest_sha256": manifest["sha256"],
        "artifacts": first_inventory,
    }
    atomic_json(final / "READY.tmp", ready)
    os.replace(final / "READY.tmp", final / "READY.json")
    fsync_dir(final)
    try:
        os.sync()
    except AttributeError:
        pass
    return final


def verify_ready_package(package_dir: Path) -> dict[str, Any]:
    ready_path = package_dir / "READY.json"
    if not ready_path.is_file():
        raise SyncError(f"package is not READY: {package_dir}")
    ready = load_json(ready_path)
    if not isinstance(ready, dict) or ready.get("schema") != "ready-v1":
        raise SyncError(f"invalid READY marker: {ready_path}")
    artifacts = ready.get("artifacts")
    if not isinstance(artifacts, list):
        raise SyncError(f"invalid READY inventory: {ready_path}")
    verify_inventory(package_dir, artifacts)
    if hash_file(package_dir / "manifest.json")["sha256"] != ready.get("manifest_sha256"):
        raise SyncError("manifest hash does not match READY")
    return ready


def local_copy(package_dir: Path, transaction_id: str) -> Path:
    root = target_state_root() / "staging" / transaction_id
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    for source in iter_files(package_dir):
        rel = source.relative_to(package_dir)
        copy_verified(source, root / rel)
    verify_ready_package(root)
    return root


def receipts(mountpoint: Path) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    directory = media_root(mountpoint) / "results"
    try:
        device = mountpoint.stat().st_dev
        local_media_entry(directory.parent, device, directory=True)
        local_media_entry(directory, device, directory=True)
    except (SyncError, OSError):
        return result
    for path in sorted(directory.glob("*.json")):
        try:
            local_media_entry(path, device)
            value = load_json(path)
        except (SyncError, OSError, ValueError, RecursionError):
            continue
        if isinstance(value, dict) and value.get("schema") == "result-v1":
            result.append(value)
    return result


def pending_results_dir(media_id: str) -> Path:
    return target_state_root() / "pending-results" / media_id


def queue_result(media_id: str, result: dict[str, Any]) -> Path:
    path = pending_results_dir(media_id) / f"{result['transaction_id']}.json"
    atomic_json(path, result)
    return path


def replay_pending(mountpoint: Path) -> int:
    marker = read_media_marker(mountpoint)
    pending = pending_results_dir(str(marker["media_id"]))
    if not pending.is_dir():
        return 0
    destination = media_root(mountpoint) / "results"
    destination.mkdir(parents=True, exist_ok=True)
    count = 0
    for path in sorted(pending.glob("*.json")):
        target = destination / path.name
        try:
            copy_verified(path, target)
        except (OSError, SyncError):
            continue
        path.unlink(missing_ok=True)
        count += 1
    return count


def normal_unmount(mountpoint: Path) -> bool:
    """Attempt a normal unmount only; never force or lazy unmount."""
    result = run(["umount", str(mountpoint)], check=False)
    if result.returncode != 0:
        return False
    check = run(["findmnt", "-n", "-o", "TARGET", "-T", str(mountpoint)], check=False)
    if check.returncode != 0:
        return True
    observed = check.stdout.strip()
    return observed != str(mountpoint)


def discover_target_media() -> list[tuple[Path, bool]]:
    """Discover marked media and, as root, privately mount unmounted candidates."""
    if os.name == "nt" or shutil.which("lsblk") is None:
        return []
    result = run(
        [
            "lsblk",
            "--json",
            "--output",
            "NAME,PATH,FSTYPE,LABEL,UUID,PARTUUID,MOUNTPOINTS,PARTTYPE,TYPE",
        ],
        check=False,
    )
    if result.returncode != 0:
        return [(path, False) for path in discover_media()]
    try:
        doc = json.loads(result.stdout)
    except json.JSONDecodeError:
        return [(path, False) for path in discover_media()]
    found: list[tuple[Path, bool]] = []
    private_root = Path("/run/repo-offline-sync/media")

    def visit(node: dict[str, Any]) -> None:
        label = str(node.get("label") or "")
        fstype = str(node.get("fstype") or "").lower()
        parttype = str(node.get("parttype") or "").lower()
        device = str(node.get("path") or "")
        supported = fstype in {"ext4", "exfat", "ntfs", "ntfs3"}
        skip = label.upper() == "VTOYEFI" or fstype == "iso9660" or parttype == "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"
        mounts = [Path(str(raw)) for raw in (node.get("mountpoints") or []) if raw]
        if supported and not skip:
            marked = [mount for mount in mounts if (media_root(mount) / "media.json").is_file()]
            found.extend((mount, False) for mount in marked)
            if not mounts and hasattr(os, "geteuid") and os.geteuid() == 0 and device:
                key = str(node.get("uuid") or node.get("partuuid") or node.get("name") or uuid.uuid4().hex)
                key = "".join(ch for ch in key if ch.isalnum() or ch in "-_")[:80]
                mount = private_root / key
                mount.mkdir(parents=True, exist_ok=True)
                mounted = run(["mount", "-o", "ro,nosuid,nodev,noexec", device, str(mount)], check=False)
                if mounted.returncode == 0:
                    if (media_root(mount) / "media.json").is_file():
                        run(["umount", str(mount)], check=False)
                        writable = run(["mount", "-o", "nosuid,nodev,noexec", device, str(mount)], check=False)
                        if writable.returncode != 0:
                            readonly = run(["mount", "-o", "ro,nosuid,nodev,noexec", device, str(mount)], check=False)
                            if readonly.returncode != 0:
                                try:
                                    mount.rmdir()
                                except OSError:
                                    pass
                            else:
                                found.append((mount, True))
                        else:
                            found.append((mount, True))
                    else:
                        run(["umount", str(mount)], check=False)
                        try:
                            mount.rmdir()
                        except OSError:
                            pass
        for child in node.get("children") or []:
            if isinstance(child, dict):
                visit(child)

    for node in doc.get("blockdevices") or []:
        if isinstance(node, dict):
            visit(node)
    unique: dict[str, tuple[Path, bool]] = {}
    for path, owned in found:
        unique[str(path)] = (path, owned)
    return sorted(unique.values(), key=lambda item: str(item[0]))
