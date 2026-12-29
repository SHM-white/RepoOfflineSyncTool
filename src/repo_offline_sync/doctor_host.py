"""Read-only diagnostics for the packaging host."""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from html import escape
from pathlib import Path
from typing import Any

from repo_offline_sync.configuration import profile_path, read_profile, repository_identity
from repo_offline_sync.core import SyncError, load_json
from repo_offline_sync.diagnostics import Report
from repo_offline_sync.gitrepo import (
    discover_graph, discover_lfs, git, read_only_worktree_status, repository_source,
)
from repo_offline_sync.media import local_media_entry, media_mountpoint, media_root, read_operational_marker
from repo_offline_sync.media_maintenance import package_state
from repo_offline_sync.media_verify import verify_media
from repo_offline_sync.receipt_analytics import analyze_media_receipts
from repo_offline_sync.profile_validation import destination_risk, profile_errors
from repo_offline_sync.result_reporting import one_line


def _profile(report: Report, common: Path, remote: str) -> None:
    try:
        path = profile_path(repository_identity(common, remote))
        profile = read_profile(path)
    except (OSError, RuntimeError, ValueError) as exc:
        report.add("profile", "FAIL", f"无法读取主机 Profile：{exc}", "修复 Profile 文件后运行 profile validate。")
        return
    if profile is None:
        report.add("profile", "FAIL", f"尚未初始化主机 Profile：{path}", "请对该仓库运行 profile init。")
        return
    errors = profile_errors(profile)
    if errors:
        report.add("profile", "FAIL", f"主机 Profile 静态校验失败：{path}", "请按字段修正 Profile。", path=str(path), errors=errors)
        return
    destination = profile["destination"]
    policy = profile.get("failure_policy", "rollback")
    report.add(
        "profile", "OK", f"主机 Profile 已初始化且通过静态校验 · destination={destination} · failure_policy={policy}",
        path=str(path), destination=destination, failure_policy=policy,
    )
    if destination_risk(destination, profile["service_user"]):
        report.add("profile.destination_risk", "WARN", "Profile 配置了高风险部署路径。", "发布时请核对目标路径并确认。")


def _repository_facts(report: Report, path: Path, common: Path, remote: str) -> dict[str, Any]:
    try:
        shallow = git(path, "rev-parse", "--is-shallow-repository")
        if shallow == "true":
            report.add("repository.shallow", "FAIL", f"仓库是浅克隆：{path}", "请在联网时补齐 Git 历史。", path=str(path))
        elif shallow == "false":
            report.add("repository.shallow", "OK", f"仓库不是浅克隆：{path}", path=str(path))
        else:
            raise SyncError("Git 未返回浅克隆状态")
    except (SyncError, OSError) as exc:
        report.add("repository.shallow", "FAIL", f"无法判断浅克隆状态：{path}", "请核对 Git 版本和仓库元数据。", errors=[str(exc)])
    try:
        dirty, uncertain = read_only_worktree_status(path)
        if dirty:
            report.add("repository.worktree", "FAIL", f"工作区有 {dirty} 项变更：{path}", "提交、暂存到 stash 或清理本地变更后再打包。", path=str(path), changes=dirty, filter_checks=uncertain)
        elif uncertain:
            report.add("repository.worktree", "WARN", f"有 {uncertain} 项工作区差异需要过滤器复核：{path}", "请在打包前单独核对这些文件的正常 Git 状态。", path=str(path), filter_checks=uncertain)
        else:
            report.add("repository.worktree", "OK", f"工作区干净：{path}", path=str(path))
    except (SyncError, OSError) as exc:
        report.add("repository.worktree", "FAIL", f"无法读取工作区状态：{path}", "请检查索引、文件读取权限和 Git 配置。", errors=[str(exc)])
    commit = git(path, "rev-parse", "--verify", "HEAD^{commit}")
    object_format = git(path, "rev-parse", "--show-object-format")
    if object_format not in {"sha1", "sha256"}:
        raise SyncError(f"不支持的 Git 对象格式：{object_format}")
    return {"path": path, "commit": commit, "common_git_dir": common, "remote": remote, "object_format": object_format}


def _repository(report: Report, repo: Path) -> None:
    try:
        root, common, remote = repository_source(repo)
    except (OSError, RuntimeError, ValueError) as exc:
        report.add("repository", "FAIL", f"无法打开 Git 仓库：{repo}", "请指定已存在的 Git 工作区。", errors=[str(exc)])
        return
    report.add("repository", "OK", f"Git 仓库：{root}", path=str(root))
    _profile(report, common, remote)
    try:
        facts = _repository_facts(report, root, common, remote)
    except (SyncError, OSError) as exc:
        report.add("repository.head", "FAIL", f"无法读取仓库的 HEAD：{root}", "请确认当前分支已有本地提交。", errors=[str(exc)])
        return

    def inspect_child(path: Path) -> dict[str, Any]:
        return _repository_facts(report, *repository_source(path))

    try:
        graph = discover_graph(root, "doctor", root_facts=facts, inspect_repository=inspect_child)
    except (OSError, RuntimeError, ValueError) as exc:
        report.add("repository.submodules", "FAIL", "递归子模块检查未通过。", "请核对 .gitmodules，补齐子模块，并检出 Git 记录的提交。", errors=[str(exc)])
        graph = [{"repo_id": "doctor", "relative_path": ".", "source_path": str(root), "common_git_dir": str(common), "target_commit": facts["commit"]}]
        complete_graph = False
    else:
        report.add("repository.submodules", "OK", f"已核对 {len(graph) - 1} 个本地子模块及其提交。", count=len(graph) - 1)
        complete_graph = True

    try:
        lfs = discover_lfs(graph)
    except (SyncError, OSError, ValueError) as exc:
        report.add("repository.lfs", "FAIL", "无法确认本地 Git LFS 对象齐全。", "请补齐或重新下载报错的 Git/LFS 对象后再检查。", errors=[str(exc)])
    else:
        count = len({item["oid"] for item in lfs})
        if complete_graph:
            report.add("repository.lfs", "OK", f"当前版本的 {count} 个 Git LFS 对象齐全。", objects=count)
        else:
            report.add("repository.lfs", "WARN", f"已核对根仓库的 {count} 个 Git LFS 对象。", "请修复子模块后复查整棵仓库。", objects=count)


def _media_inventory(report: Report, root: Path, media_id: str, device: int) -> None:
    ready = unready = packages_invalid = receipts = receipts_invalid = 0
    unavailable = []
    unwritable = [] if os.access(root, os.W_OK | os.X_OK) else [root.name]
    for name in ("inbox", "results", "staging"):
        directory = root / name
        try:
            local_media_entry(directory, device, directory=True)
            entries = list(directory.iterdir())
        except (SyncError, OSError):
            unavailable.append(name)
            continue
        if not os.access(directory, os.W_OK | os.X_OK):
            unwritable.append(name)
        for path in entries:
            if name == "inbox" and path.name.startswith("pkg-"):
                try:
                    _, _, is_ready = package_state(path, media_id, device)
                except (SyncError, OSError, ValueError, RecursionError):
                    packages_invalid += 1
                else:
                    ready += int(is_ready)
                    unready += int(not is_ready)
            elif name == "results" and path.suffix == ".json":
                try:
                    local_media_entry(path, device)
                    value = load_json(path)
                    if not isinstance(value, dict) or value.get("schema") != "result-v1":
                        raise ValueError("invalid receipt")
                except (SyncError, OSError, ValueError, RecursionError):
                    receipts_invalid += 1
                else:
                    receipts += 1
    report.add(
        "media.writable", "WARN" if unwritable or unavailable else "OK",
        "介质部分目录的写权限待核对。" if unwritable or unavailable else "权限检查显示介质目录可写。",
        "请检查目录权限和挂载选项。" if unwritable or unavailable else None,
        writable=not (unwritable or unavailable), unwritable_directories=unwritable,
        errors=[f"未检测到写权限：{name}" for name in unwritable],
    )
    warn = unready or packages_invalid or receipts_invalid or unavailable
    report.add(
        "media.inventory", "WARN" if warn else "OK",
        f"介质包 · 就绪 {ready} · 未就绪 {unready} · 清单无效 {packages_invalid}；回执 · 有效 {receipts} · 无效 {receipts_invalid}",
        "请核对未完成的发布或缺失、无法读取的介质目录及文件。" if warn else None,
        ready=ready, unready=unready, invalid_packages=packages_invalid, receipts=receipts,
        invalid_receipts=receipts_invalid, unavailable_directories=unavailable,
        errors=[f"目录不可用：{name}" for name in unavailable],
    )


def _media(report: Report, path: Path, *, deep_media: bool = False) -> None:
    try:
        mount = media_mountpoint(path)
    except (OSError, RuntimeError, ValueError) as exc:
        report.add("media.path", "FAIL", f"介质目录不可用：{path}", "请挂载介质并核对指定路径。", errors=[str(exc)])
        return
    report.add("media.path", "OK", f"介质目录：{mount}", path=str(mount))
    try:
        marker = read_operational_marker(mount)
        device = mount.stat().st_dev
    except (SyncError, OSError, ValueError, RecursionError) as exc:
        report.add("media.marker", "FAIL", "无法验证介质的 media.json。", "请核对是否选择了正确的已初始化介质。", errors=[str(exc)])
        return
    media_id = marker["media_id"]
    root = media_root(mount)
    report.add("media.marker", "OK", f"介质标记有效 · media_id={media_id}", media_id=media_id, filesystem=marker.get("filesystem", "unknown"))
    _media_inventory(report, root, media_id, device)
    try:
        analytics = analyze_media_receipts(mount)
    except (SyncError, OSError, ValueError, RuntimeError):
        analytics = None
    if analytics is not None and analytics.total:
        message = f"回执健康 · 共 {analytics.total} 份 · 成功率 {analytics.success_rate_pct:.1f}%"
        receipt_details: dict[str, int | float | str] = {
            "total": analytics.total,
            "success_rate_pct": analytics.success_rate_pct,
        }
        if analytics.flaky_actions:
            top_action = analytics.flaky_actions[0]
            action_name = f"{top_action.phase}/{top_action.name}"
            message += f" · 易失败动作 {action_name}"
            receipt_details["top_flaky_action"] = action_name
        report.add("media.receipt_health", "OK", message, **receipt_details)
    if not deep_media:
        return

    result = verify_media(mount, check_git_bundles=True)
    details = dict(
        packages_checked=result.packages_checked, packages_ready=result.packages_ready,
        receipts_checked=result.receipts_checked, staging_leftovers=list(result.staging_leftovers),
    )
    if result.ok:
        report.add(
            "media.deep_verify", "OK",
            f"介质深度校验通过 · 包 {result.packages_checked} · 就绪 {result.packages_ready} · 回执 {result.receipts_checked}",
            **details,
        )
    else:
        report.add(
            "media.deep_verify", "FAIL", "介质深度校验发现问题。", "请根据明细修复或重新发布异常介质包。",
            errors=[f"[{f.scope}] {f.code}: {f.message}" for f in result.findings], **details,
        )


def _markdown_cell(value: object) -> str:
    return escape(one_line(value, 500), quote=False).replace("\\", "\\\\").replace("|", r"\|")


def _format_markdown(report: Report) -> str:
    counts = {status: sum(check["status"] == status for check in report.checks) for status in ("OK", "WARN", "FAIL")}
    status = "FAIL" if counts["FAIL"] else "WARN" if counts["WARN"] else "OK"
    summary = " · ".join(f"{key} {value}" for key, value in counts.items())
    lines = [
        f"# Doctor ({report.scope})", "", f"**{status}** · {summary}", "",
        "| Check | Status | Detail | Hint |", "| --- | --- | --- | --- |",
    ]
    for check in report.checks:
        details = [check["message"], *check["details"].get("errors", ())]
        detail = "<br>".join(_markdown_cell(value) for value in details)
        hint = _markdown_cell(check["suggestion"])
        lines.append(f"| {check['id']} | {check['status']} | {detail} | {hint} |")
    return "\n".join(lines) + "\n"


def doctor(
    repo: Path, media: Path | None, *, json_output: bool, deep_media: bool = False, md_out: Path | None = None,
) -> int:
    """Run packaging host checks and optionally save a Markdown report."""
    report = Report("host")
    report.python_runtime()
    lfs = shutil.which("git-lfs")
    try:
        version = git(Path("."), "--version")
    except (SyncError, OSError):
        report.add("git", "FAIL", "Git 不可用。", "请安装 Git 并确认它在 PATH 上。")
    else:
        report.add("git", "OK", f"Git 可用 · {version}")
        if lfs is None:
            try:
                helpers = git(Path("."), "--exec-path", check=False)
            except (SyncError, OSError):
                helpers = ""
            if helpers:
                lfs = shutil.which("git-lfs", path=helpers)
        _repository(report, repo)
    if lfs:
        report.add("git-lfs", "OK", f"Git LFS 可用 · {lfs}", path=lfs)
    else:
        report.add("git-lfs", "WARN", "未找到可选工具 git-lfs。", "需要下载或修复 Git LFS 对象时请安装 Git LFS。")
    env = os.environ.get("REPO_OFFLINE_SYNC_MEDIA")
    if media is not None:
        _media(report, media, deep_media=deep_media)
    elif env:
        _media(report, Path(env), deep_media=deep_media)
    exit_code = report.print(json_output=json_output)
    if md_out is not None:
        from repo_offline_sync.cli import _write_md_out

        try:
            _write_md_out(md_out, _format_markdown(report))
        except (OSError, ValueError) as exc:
            print(f"无法写入 Markdown 报告：{exc}", file=sys.stderr)
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="只读诊断 Repo Offline Sync 打包主机")
    parser.add_argument("--repo", type=Path, default=Path("."), help="Git 工作区路径（默认为当前目录）")
    parser.add_argument("--media", type=Path, help="离线介质路径")
    parser.add_argument("--deep-media", action="store_true", help="校验介质中的包和回执")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    parser.add_argument("--md-out", type=Path, metavar="PATH", help="另存 Markdown 诊断报告")
    args = parser.parse_args(argv)
    return doctor(args.repo, args.media, json_output=args.json, deep_media=args.deep_media, md_out=args.md_out)


if __name__ == "__main__":
    raise SystemExit(main())
