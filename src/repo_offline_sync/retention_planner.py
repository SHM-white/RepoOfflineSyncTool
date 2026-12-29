"""Read-only capacity estimates for update media."""

from __future__ import annotations

import stat
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterator

from repo_offline_sync.core import SyncError, load_json
from repo_offline_sync.media import local_media_entry, media_root
from repo_offline_sync.media_maintenance import _tree_size

_KEEP_VALUES = (1, 2, 3, 5)


@dataclass(frozen=True)
class RetentionPlan:
    total_budget_bytes: int
    reserve_pct: float
    usable_budget_bytes: int
    inbox_bytes: int
    results_bytes: int
    staging_bytes: int
    used_bytes: int
    free_bytes: int
    bytes_by_repo: dict[str, int]
    unattributed_bytes: int
    package_count: int
    average_package_bytes: float
    estimated_updates_remaining: int
    projected_used_bytes_by_keep: dict[int, int]
    recommended_keep_packages: int | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _entries(directory: Path, pattern: str, device: int) -> Iterator[tuple[Path, bool]]:
    try:
        local_media_entry(directory, device, directory=True)
    except FileNotFoundError:
        return
    for path in directory.glob(pattern):
        yield path, stat.S_ISDIR(path.lstat().st_mode)


def _metadata(path: Path, device: int) -> dict[str, Any]:
    try:
        local_media_entry(path, device)
        value = load_json(path)
    except (SyncError, OSError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _repo_id(metadata: dict[str, Any]) -> str | None:
    repo = metadata.get("root_repo_id")
    return repo if isinstance(repo, str) and repo else None


def _package_repo(path: Path, manifest: dict[str, Any]) -> str:
    prefix = path.name.removeprefix("pkg-").removesuffix(".partial").partition("-")[0]
    return _repo_id(manifest) or prefix or path.name


def plan_retention(
    media_path: Path, *, total_budget_bytes: int, reserve_pct: float = 15.0,
) -> RetentionPlan:
    """Estimate retention from a mountpoint or a directory containing the media layout.

    Projected usage keeps receipts and staging intact. Packages with known generations
    are grouped by generation; the remaining packages are ranked by modification time.
    """
    if total_budget_bytes < 0:
        raise ValueError("total_budget_bytes must be non-negative")
    if not 0 <= reserve_pct <= 100:
        raise ValueError("reserve_pct must be between 0 and 100")

    media_path = media_path.expanduser()
    device = media_path.lstat().st_dev
    local_media_entry(media_path, device, directory=True)
    root = media_root(media_path)
    try:
        local_media_entry(root, device, directory=True)
    except FileNotFoundError:
        root = media_path

    inbox_bytes = results_bytes = staging_bytes = package_count = 0
    bytes_by_repo: dict[str, int] = {}
    package_repos: dict[str, str] = {}
    generation_sizes: dict[str, dict[tuple[int, int, str], int]] = {}

    for path, directory in _entries(root / "inbox", "pkg-*", device):
        if not directory:
            continue
        size, info = _tree_size(path, device, directory=True)
        manifest = _metadata(path / "manifest.json", device)
        repo = _package_repo(path, manifest)
        generation = manifest.get("generation")
        if type(generation) is int and generation > 0:
            rank = (generation, 0, "")
        else:
            rank = (0, info.st_mtime_ns, path.name)
        sizes = generation_sizes.setdefault(repo, {})
        sizes[rank] = sizes.get(rank, 0) + size
        package_repos[path.name.removeprefix("pkg-")] = repo
        bytes_by_repo[repo] = bytes_by_repo.get(repo, 0) + size
        inbox_bytes += size
        package_count += 1

    for path, directory in _entries(root / "results", "*.json", device):
        if directory:
            continue
        size, _ = _tree_size(path, device, directory=False)
        results_bytes += size
        receipt = _metadata(path, device)
        repo = _repo_id(receipt)
        package_id = receipt.get("package_id")
        if repo is None and isinstance(package_id, str):
            repo = package_repos.get(package_id)
        if repo is not None:
            bytes_by_repo[repo] = bytes_by_repo.get(repo, 0) + size

    for path, directory in _entries(root / "staging", "*", device):
        size, _ = _tree_size(path, device, directory=directory)
        staging_bytes += size
        if directory:
            repo = _package_repo(path, _metadata(path / "manifest.json", device))
            bytes_by_repo[repo] = bytes_by_repo.get(repo, 0) + size

    used_bytes = inbox_bytes + results_bytes + staging_bytes
    usable_budget_bytes = int(total_budget_bytes * (1 - reserve_pct / 100.0))
    free_bytes = max(0, usable_budget_bytes - used_bytes)
    retained_sizes = [
        [sizes[rank] for rank in sorted(sizes, reverse=True)[:max(_KEEP_VALUES)]]
        for sizes in generation_sizes.values()
    ]
    projected = {
        keep: results_bytes + staging_bytes + sum(sum(sizes[:keep]) for sizes in retained_sizes)
        for keep in _KEEP_VALUES
    }
    # Use integer arithmetic to check whether the remaining space fits an average package.
    recommended = max(
        (keep for keep, used in projected.items()
         if inbox_bytes and (usable_budget_bytes - used) * package_count >= inbox_bytes),
        default=None,
    )
    return RetentionPlan(
        total_budget_bytes=total_budget_bytes,
        reserve_pct=reserve_pct,
        usable_budget_bytes=usable_budget_bytes,
        inbox_bytes=inbox_bytes,
        results_bytes=results_bytes,
        staging_bytes=staging_bytes,
        used_bytes=used_bytes,
        free_bytes=free_bytes,
        bytes_by_repo=bytes_by_repo,
        unattributed_bytes=used_bytes - sum(bytes_by_repo.values()),
        package_count=package_count,
        average_package_bytes=inbox_bytes / package_count if package_count else 0.0,
        estimated_updates_remaining=free_bytes * package_count // inbox_bytes if inbox_bytes else 0,
        projected_used_bytes_by_keep=projected,
        recommended_keep_packages=recommended,
    )


def format_retention_plan(plan: RetentionPlan) -> str:
    lines = [
        f"介质可用预算 {plan.usable_budget_bytes} 字节（预留 {plan.reserve_pct:g}%），"
        f"已用 {plan.used_bytes} 字节，剩余 {plan.free_bytes} 字节。",
        f"更新包 {plan.inbox_bytes} 字节，回执 {plan.results_bytes} 字节，暂存 {plan.staging_bytes} 字节。",
    ]
    if plan.average_package_bytes:
        lines.append(f"按当前平均包大小，预计还能存放 {plan.estimated_updates_remaining} 次更新。")
    if plan.recommended_keep_packages is not None:
        lines.append(f"建议使用 --keep-packages {plan.recommended_keep_packages}。")
    elif plan.average_package_bytes:
        lines.append("当前预算下，各保留档位均无法为下一次更新留出足够空间。")
    else:
        lines.append("暂无可用于估算的更新包大小。")
    return "\n".join(lines)
