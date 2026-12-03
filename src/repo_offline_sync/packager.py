"""Host-side packaging orchestration."""

from __future__ import annotations

import os
import shutil
import sys
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from repo_offline_sync._package_plan import PackagePlan, plan_package, save_media_receipts
from repo_offline_sync.configuration import cache_root, default_profile, profile_path, read_profile, repository_identity, save_profile
from repo_offline_sync.core import SyncError, atomic_json, hash_file
from repo_offline_sync.gitrepo import create_bundle, create_full_bundle, repository_facts
from repo_offline_sync.media import (
    discover_media, initialize_media, media_mountpoint, media_root, publish_package,
    read_media_marker, read_operational_marker,
)
from repo_offline_sync.profile_tool import choose, configure_profile, print_actions, prompt
from repo_offline_sync.profile_validation import destination_risk, normalized_actions, require_valid_profile


def _yes_no(label: str) -> bool:
    return choose(label, [("yes", "是"), ("no", "否")], default=2) == "yes"


def _confirm_destination(profile: dict[str, Any], *, no_prompt: bool) -> None:
    destination = profile["destination"]
    if not destination_risk(destination, profile["service_user"]):
        return
    if no_prompt or not sys.stdin.isatty():
        raise SyncError("高风险目标路径必须在交互式终端中确认，请关闭 --no-prompt", 2)
    if not profile.get("danger_enabled", False):
        print(f"警告：目标路径 {destination} 需要高风险部署确认。")
        if not _yes_no("是否允许此配置使用高风险目标路径？"):
            raise SyncError("已取消启用高风险目标路径", 2)
    print(f"再次确认：更新将部署到高风险路径 {destination}")
    if not _yes_no("确认继续打包？"):
        raise SyncError("已取消高风险目标路径操作", 2)
    profile["danger_enabled"] = True


def _choose_media(media: Path | None, *, no_prompt: bool, dry_run: bool) -> Path | None:
    env_path = os.environ.get("REPO_OFFLINE_SYNC_MEDIA")
    explicit = media is not None or bool(env_path)
    if media is not None:
        mount = media
    elif env_path:
        mount = Path(env_path)
    else:
        choices = discover_media()
        if len(choices) == 1:
            mount = choices[0]
            print(f"已自动选择更新介质：{mount}")
        elif dry_run:
            if choices:
                print("检测到多个更新介质，可通过 --media 指定其中一个查看该介质上的回执。")
            return None
        elif no_prompt:
            raise SyncError("请使用 --media 或 REPO_OFFLINE_SYNC_MEDIA 指定介质路径", 2)
        elif choices:
            mount = Path(choose("选择已初始化的更新介质", [(str(item), str(item)) for item in choices]))
        else:
            value = prompt("请输入已挂载的移动介质路径")
            if not value:
                raise SyncError("未指定介质路径", 2)
            mount = Path(value)
    mount = media_mountpoint(mount)
    if (media_root(mount) / "media.json").exists():
        read_media_marker(mount)
    elif not dry_run:
        if not explicit and not _yes_no(f"介质 {mount} 尚未初始化，是否现在初始化？"):
            raise SyncError("介质尚未初始化，已取消打包", 2)
        initialize_media(mount, explicit=True)
    return mount


def _describe_plan(plan: PackagePlan, profile: dict[str, Any], mount: Path | None, *, full: bool, created: bool) -> None:
    print("打包计划（干跑）")
    print(f"  HEAD：{plan.graph[0]['target_commit']} · 预计发布代次：{plan.generation}")
    print(f"  目标 ID：{profile['target_id']} · 部署路径：{profile['destination']}")
    if created:
        print("  Profile 尚未创建，预览使用默认配置。")
    if destination_risk(profile["destination"], profile["service_user"]):
        print("  此目标路径在正式打包时需要人工确认。")
    if mount is None:
        print("  介质：未选择，仅根据本地回执缓存计算基准")
    else:
        marker = media_root(mount) / "media.json"
        status = "已初始化" if marker.is_file() else "尚未初始化"
        print(f"  介质：{mount}（{status}）")
    base_status = "无可用成功回执" if plan.receipt_generation is None else f"第 {plan.receipt_generation} 代成功回执"
    print(f"  增量基准：{base_status} · 完整备用包：{'包含' if full else '不包含'}")
    print(f"  仓库（含 {len(plan.graph) - 1} 个子模块）")
    for node in plan.graph:
        repo_id = node["repo_id"]
        commit = node["target_commit"]
        base = plan.bases.get(repo_id)
        jobs = plan.bundles[repo_id]
        kinds = ["全量" if job is None else "增量" for job in jobs]
        if not kinds:
            kinds = ["提交未变化，无需 bundle" if base == commit else "无可用增量，目标机可能需要全量包"]
        print(f"    {node['relative_path']} @ {commit}，基准 {base or '无'}，{' + '.join(kinds)}")
    unique_lfs = {item["oid"]: item["size"] for item in plan.lfs}
    print(f"  Git LFS：{len(plan.lfs)} 个指针，{len(unique_lfs)} 个本地对象（{sum(unique_lfs.values())} 字节）")
    for item in plan.lfs:
        print(f"    {item['repo_path']}/{item['file']} · {item['oid']} · {item['size']} 字节")
    print("  自定义动作")
    print_actions(normalized_actions(profile), show_rollback=False)


@dataclass(frozen=True)
class PublicationPreview:
    repo: Path
    mount: Path
    media_id: str | None
    profile_file: Path
    profile: dict[str, Any]
    incremental: PackagePlan
    filter_checks: tuple[tuple[Path, int], ...]

    @property
    def recommended_full(self) -> bool:
        plan = self.incremental
        return any(
            not plan.bundles[node["repo_id"]] and plan.bases.get(node["repo_id"]) != node["target_commit"]
            for node in plan.graph
        )

    def plan(self, full: bool) -> PackagePlan:
        if not full:
            return self.incremental
        return replace(self.incremental, bundles={
            repo_id: [*bundles, None] for repo_id, bundles in self.incremental.bundles.items()
        })


def preview_publication(repo: Path, media: Path) -> PublicationPreview:
    """Plan a publication without running clean filters or writing profile/media state."""
    filter_checks: list[tuple[Path, int]] = []

    def inspect(path: Path) -> dict[str, Any]:
        facts = repository_facts(path, read_only=True)
        if facts["filter_checks"]:
            filter_checks.append((facts["path"], facts["filter_checks"]))
        return facts

    facts = inspect(repo)
    path = profile_path(repository_identity(facts["common_git_dir"], facts["remote"]))
    profile = read_profile(path)
    if profile is None:
        raise SyncError(f"请先在 Profile 配置中初始化此仓库：{path}", 2)
    require_valid_profile(profile)
    mount = media_mountpoint(media)
    try:
        media_id = read_operational_marker(mount)["media_id"]
    except FileNotFoundError:
        media_id = None
    plan = plan_package(facts, mount if media_id else None, profile, False, inspect_repository=inspect)
    return PublicationPreview(facts["path"], mount, media_id, path, profile, plan, tuple(filter_checks))


def describe_publication(preview: PublicationPreview, *, full: bool) -> None:
    """Print the bundle plan for the selected strategy."""
    _describe_plan(preview.plan(full), preview.profile, preview.mount, full=full, created=False)
    print(f"  失败策略：{preview.profile.get('failure_policy', 'rollback')}")
    for path, count in preview.filter_checks:
        print(f"[WARN] {path} 有 {count} 项需 Git 过滤器复核，发布前会重新检查。")


def _segment_target(generation: int, base_generation: int | None) -> int:
    age = generation if base_generation is None else max(0, generation - base_generation)
    if age <= 3:
        return 25 * 1024 * 1024
    if age <= 10:
        return 50 * 1024 * 1024
    return 95 * 1024 * 1024


def _build_planned_package(
    mount: Path, profile: dict[str, Any], plan: PackagePlan, full_fallback: bool, *,
    expected_media_id: str | None = None,
) -> tuple[Path, dict[str, Any]]:
    marker = read_media_marker(mount)
    if expected_media_id is not None and marker["media_id"] != expected_media_id:
        raise SyncError("介质已更换，请重新预览打包计划。", 2)
    save_media_receipts(profile["target_id"], plan.media_receipts)
    if not full_fallback and any(
        not plan.bundles[node["repo_id"]] and plan.bases.get(node["repo_id"]) != node["target_commit"]
        for node in plan.graph
    ):
        print("警告：部分仓库没有可用的增量基准；目标机可能提示需要完整包。")
    package_id = uuid.uuid4().hex
    work = cache_root() / "packages" / package_id
    (work / "bundles").mkdir(parents=True)
    (work / "lfs").mkdir()

    repositories: list[dict[str, Any]] = []
    artifacts: list[dict[str, Any]] = []
    for node in plan.graph:
        source = Path(node["source_path"])
        repo_id = node["repo_id"]
        commit = node["target_commit"]
        bundles: list[dict[str, Any]] = []
        for base in plan.bundles[repo_id]:
            kind = "full" if base is None else "incremental"
            rel = f"bundles/{repo_id}-{kind}.bundle"
            if base is None:
                info = create_full_bundle(source, commit, work / rel)
                tier = None
            else:
                info = create_bundle(source, commit, work / rel, base)
                if info is None or info["kind"] != kind:
                    raise SyncError(f"增量基准在打包期间发生变化：{repo_id}，请重试")
                tier = _segment_target(plan.generation, None)
            artifact = {"path": rel, "size": info["size"], "sha256": info["sha256"]}
            artifacts.append(artifact)
            bundles.append({
                **artifact,
                "kind": kind,
                "base_commit": base,
                "target_commit": commit,
                "tier_target_bytes": tier,
                "oversize": tier is not None and info["size"] > tier,
            })
        repositories.append({
            **{key: node[key] for key in ("repo_id", "parent_repo_id", "relative_path", "target_commit", "remote", "object_format")},
            "bundles": bundles,
        })

    seen_lfs: set[str] = set()
    manifest_lfs: list[dict[str, Any]] = []
    for item in plan.lfs:
        oid = item["oid"]
        rel = f"lfs/{oid}"
        target = work / rel
        if oid not in seen_lfs:
            shutil.copy2(Path(item["source_object"]), target)
            digest = hash_file(target)
            artifacts.append({"path": rel, "sha256": digest["sha256"], "size": digest["size"]})
            seen_lfs.add(oid)
        manifest_lfs.append({key: item[key] for key in ("repo_id", "repo_path", "file", "oid", "size")} | {"path": rel})

    manifest = {
        "schema": "manifest-v1",
        "package_id": package_id,
        "target_id": profile["target_id"],
        "media_id": marker["media_id"],
        "generation": plan.generation,
        "root_repo_id": profile["repo_id"],
        "target_commit": plan.graph[0]["target_commit"],
        "destination": profile["destination"],
        "service_user": profile["service_user"],
        "service_unit": profile.get("service_unit", ""),
        "failure_policy": profile.get("failure_policy", "rollback"),
        "persistent_paths": profile.get("persistent_paths", []),
        "actions": normalized_actions(profile),
        "pairing_token": profile["pairing_token"],
        "dangerous_confirmed": destination_risk(profile["destination"], profile["service_user"]),
        "full_fallback_included": full_fallback,
        "repositories": repositories,
        "lfs_files": manifest_lfs,
        "artifacts": artifacts,
    }
    atomic_json(work / "manifest.json", manifest)
    return work, manifest


def build_package(repo: Path, mount: Path, profile_path: Path, profile: dict[str, Any], full_fallback: bool) -> tuple[Path, dict[str, Any]]:
    """Build locally using the supplied profile and initialized media."""
    require_valid_profile(profile)
    plan = plan_package(repository_facts(repo), mount, profile, full_fallback)
    return _build_planned_package(mount, profile, plan, full_fallback)


def _publish_plan(
    mount: Path, path: Path, profile: dict[str, Any], plan: PackagePlan, full: bool, *,
    expected_media_id: str | None = None, expected_profile: dict[str, Any] | None = None,
) -> Path:
    work, manifest = _build_planned_package(mount, profile, plan, full, expected_media_id=expected_media_id)
    final = publish_package(work, mount, manifest["package_id"], expected_media_id=expected_media_id)
    print(f"打包完成：{manifest['package_id']}")
    print(f"发布位置：{final}")
    if expected_profile is not None and read_profile(path) != expected_profile:
        raise SyncError(f"更新包已发布，但 Profile 已被其他操作修改，未写回代次：{path}", 2)
    profile["generation"] = manifest["generation"]
    try:
        save_profile(path, profile)
    except OSError as exc:
        raise SyncError(f"更新包已发布，但保存 Profile 代次失败：{path} · {exc}", 8) from exc
    return final


def publish_preview(preview: PublicationPreview, *, full: bool, destination_confirmed: bool = False) -> Path:
    """Publish after checking that the repository, Profile and media match the preview."""
    mount = preview.mount
    if preview.media_id is None:
        raise SyncError("介质尚未初始化，请初始化后重新预览。", 2)
    if read_operational_marker(mount)["media_id"] != preview.media_id:
        raise SyncError("介质已更换，请重新预览打包计划。", 2)
    facts = repository_facts(preview.repo)
    path = profile_path(repository_identity(facts["common_git_dir"], facts["remote"]))
    if path != preview.profile_file or read_profile(path) != preview.profile:
        raise SyncError("仓库身份或 Profile 已变化，请重新预览打包计划。", 2)
    profile = preview.profile.copy()
    if destination_risk(profile["destination"], profile["service_user"]):
        if not destination_confirmed:
            raise SyncError("请先确认高风险目标路径。", 2)
        profile["danger_enabled"] = True
    if plan_package(facts, mount, profile, False) != preview.incremental:
        raise SyncError("提交、子模块、LFS 或历史回执已变化，请重新预览打包计划。", 2)
    return _publish_plan(
        mount, path, profile, preview.plan(full), full,
        expected_media_id=preview.media_id, expected_profile=preview.profile,
    )


def package_repository(
    repo: Path,
    *,
    media: Path | None = None,
    full: bool | None = None,
    dry_run: bool = False,
    no_prompt: bool = False,
) -> Path | None:
    """Publish a package, or print its plan without writing when dry_run is set."""
    facts = repository_facts(repo)
    identity = repository_identity(facts["common_git_dir"], facts["remote"])
    path = profile_path(identity)
    profile = read_profile(path)
    created = profile is None
    if profile is None:
        profile = default_profile(identity, facts["common_git_dir"], facts["remote"])
        if not (dry_run or no_prompt):
            print(f"正在创建此仓库的主机配置：{path}")
            configure_profile(profile)
    require_valid_profile(profile)
    if not dry_run:
        _confirm_destination(profile, no_prompt=no_prompt)
        save_profile(path, profile)
        if created and no_prompt:
            print(f"已创建默认 Profile：{path}。部署前请核对目标 ID 和配对令牌。")
    mount = _choose_media(media, no_prompt=no_prompt, dry_run=dry_run)
    if full is None:
        full = not (dry_run or no_prompt) and _yes_no("是否同时加入完整备用包？（体积更大，新目标机首次部署通常需要）")
    plan = plan_package(facts, mount, profile, full)
    if dry_run:
        _describe_plan(plan, profile, mount, full=full, created=created)
        return None
    if mount is None:
        raise SyncError("未选择更新介质", 2)
    return _publish_plan(mount, path, profile, plan, full)
