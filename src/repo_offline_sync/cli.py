"""Unified host CLI for packaging, profiles and removable media."""

from __future__ import annotations

import argparse
import json
import math
import sys
from contextlib import nullcontext, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from repo_offline_sync.bundle_audit import audit_package_bundles, format_bundle_audit
from repo_offline_sync.core import SyncError, load_json
from repo_offline_sync.deploy_simulator import format_simulation_report, simulate_deployment
from repo_offline_sync.media import media_mountpoint, media_root, read_media_marker, receipts
from repo_offline_sync.media_verify import format_verification_report, verify_media
from repo_offline_sync.package_diff import diff_packages, format_package_diff_markdown, format_package_diff_text
from repo_offline_sync.packager import package_repository
from repo_offline_sync.profile_tool import (
    EDITABLE_FIELDS,
    TEMPLATES,
    add_action,
    existing_profile,
    init_profile,
    load_pairing_json,
    print_actions,
    remove_action,
    set_profile,
    show_profile,
    validate_profile,
)
from repo_offline_sync.profile_validation import ACTION_PHASES, FAILURE_POLICIES, normalized_actions, require_valid_profile
from repo_offline_sync.receipt_analytics import analyze_media_receipts, format_receipt_analytics
from repo_offline_sync.result_reporting import action_reports, format_action_report, one_line
from repo_offline_sync.retention_planner import format_retention_plan, plan_retention


def _repo_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("repo", nargs="?", type=Path, default=Path("."), help="源 Git 仓库（默认当前目录）")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python3 -m repo_offline_sync.cli", description="离线 Git 更新工具")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("tui", help="打开主机交互菜单（默认）")

    package = commands.add_parser("package", help="预览或发布更新包")
    _repo_argument(package)
    package.add_argument("--media", type=Path, metavar="PATH", help="介质路径，优先于 REPO_OFFLINE_SYNC_MEDIA")
    bundle = package.add_mutually_exclusive_group()
    bundle.add_argument("--full", action="store_true", dest="full", help="包含完整备用包")
    bundle.add_argument("--no-full", action="store_false", dest="full", help="仅生成可用的增量 bundle")
    package.set_defaults(full=None)
    package.add_argument("--dry-run", action="store_true", help="只读预览，不写入介质")
    package.add_argument("--json", action="store_true", help="将预览报告以结构化 JSON 输出到标准输出（须同时指定 --dry-run）")
    package.add_argument("--md-out", type=Path, metavar="PATH", help="将预览报告写入 Markdown 文件（须同时指定 --dry-run）")
    package.add_argument("--json-out", type=Path, metavar="PATH", help="将预览报告写入 JSON 文件（须同时指定 --dry-run）")
    package.add_argument("--no-prompt", action="store_true", help="采用默认值；需要人工确认时直接报错")

    doctor = commands.add_parser("doctor", help="只读检查主机环境、仓库、Profile 和介质")
    _repo_argument(doctor)
    doctor.add_argument("--media", type=Path, metavar="PATH", help="介质路径，优先于 REPO_OFFLINE_SYNC_MEDIA")
    doctor.add_argument("--deep-media", action="store_true", help="对介质执行只读深度校验（READY 清单、SHA-256 与 Git bundle）")
    doctor.add_argument("--json", action="store_true", help="输出结构化 JSON")
    doctor.add_argument("--json-out", type=Path, metavar="PATH", help="将 JSON 诊断结果写入指定路径")
    doctor.add_argument("--md-out", type=Path, metavar="PATH", help="将 Markdown 报告写入指定路径")

    profile = commands.add_parser("profile", help="创建、查看、修改或校验主机 Profile")
    profiles = profile.add_subparsers(dest="profile_command", required=True)
    init = profiles.add_parser("init", help="从模板创建 Profile")
    _repo_argument(init)
    init.add_argument("--template", choices=TEMPLATES)
    init.add_argument("--non-interactive", action="store_true", help="使用模板默认值")
    for name, help_text in (
        ("show", "展示 Profile 和部署阶段摘要"),
        ("validate", "离线校验 Profile"),
        ("list-actions", "列出各阶段动作"),
    ):
        report_parser = profiles.add_parser(name, help=help_text)
        _repo_argument(report_parser)
        report_parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
        report_parser.add_argument("--json-out", type=Path, metavar="PATH", help="将结构化 JSON 报告写入指定路径")
        report_parser.add_argument("--md-out", type=Path, metavar="PATH", help="将 Markdown 报告写入指定路径")

    simulate = profiles.add_parser("simulate", help="离线模拟部署和回滚")
    _repo_argument(simulate)
    simulate.add_argument("--fail-phase", metavar="PHASE", help="在指定阶段模拟失败")
    simulate.add_argument("--fail-action", metavar="NAME", help="在指定动作模拟失败")
    simulate.add_argument("--json", action="store_true", help="输出结构化 JSON")
    simulate.add_argument("--json-out", type=Path, metavar="PATH", help="将结构化 JSON 报告写入指定路径")
    simulate.add_argument("--md-out", type=Path, metavar="PATH", help="将 Markdown 报告写入指定路径")

    edit = profiles.add_parser("set", help="更新现有 Profile，校验通过后保存")
    _repo_argument(edit)
    edit.add_argument("--target-id", help="目标机 ID")
    edit.add_argument("--pairing-token", help="目标机配对令牌")
    edit.add_argument("--from-target-json", type=Path, metavar="PATH", help="从目标机 JSON 导入 ID 和令牌，不能与手动配对选项同用")
    edit.add_argument("--destination", help="目标机上的绝对 POSIX 路径")
    edit.add_argument("--service-user", help="Ubuntu 服务用户")
    edit.add_argument("--service-unit", help="systemd 服务单元，使用 --service-unit= 清空")
    edit.add_argument("--failure-policy", choices=FAILURE_POLICIES)
    paths = edit.add_mutually_exclusive_group()
    paths.add_argument("--persistent-path", dest="persistent_paths", action="append", metavar="PATH", help="替换保留路径清单，可重复")
    paths.add_argument("--persistent-paths", action="extend", nargs="+", metavar="PATH", help="一次指定多个保留路径")
    paths.add_argument("--clear-persistent-paths", dest="persistent_paths", action="store_const", const=[], help="清空保留路径清单")
    edit.add_argument("--danger-enabled", action=argparse.BooleanOptionalAction, help="设置 Profile 中的高风险路径标记")

    add = profiles.add_parser(
        "add-action",
        help="向指定阶段添加 argv 动作",
        epilog="使用 -- 分隔动作命令及其参数。post_rollback 在自动回滚恢复路径和服务后执行。",
    )
    _repo_argument(add)
    add.add_argument("--phase", required=True, choices=ACTION_PHASES)
    add.add_argument("--name", required=True)
    add.add_argument("--cwd", default=".")
    add.add_argument("--timeout", type=int, default=300, metavar="SECONDS")
    add.add_argument("--user")
    add.add_argument("--env", action="extend", nargs="+", default=[], metavar="KEY=VALUE")

    remove = profiles.add_parser("remove-action", help="按阶段内的名称或序号删除动作")
    _repo_argument(remove)
    remove.add_argument("--phase", required=True, choices=ACTION_PHASES)
    selector = remove.add_mutually_exclusive_group(required=True)
    selector.add_argument("--name", help="list-actions 中显示的动作名称")
    selector.add_argument("--index", type=int, metavar="N", help="list-actions 中该阶段内从 1 开始的序号")

    media = commands.add_parser("media", help="查看、校验或清理更新介质")
    media_commands = media.add_subparsers(dest="media_command", required=True)
    inspect = media_commands.add_parser("inspect", help="查看介质标记、待更新包和历史回执")
    inspect.add_argument("path", type=Path, help="介质目录")
    inspect.add_argument("--json", action="store_true", help="输出结构化 JSON")
    inspect.add_argument("--json-out", type=Path, metavar="PATH", help="将结构化 JSON 报告写入指定路径")
    inspect.add_argument("--md-out", type=Path, metavar="PATH", help="将 Markdown 报告写入指定路径")
    stats = media_commands.add_parser("stats", help="统计介质回执、成功率和动作耗时")
    stats.add_argument("path", type=Path, help="介质目录")
    stats.add_argument("--json", action="store_true", help="输出结构化 JSON")
    stats.add_argument("--json-out", type=Path, metavar="PATH", help="将结构化 JSON 报告写入指定路径")
    stats.add_argument("--md-out", type=Path, metavar="PATH", help="将 Markdown 报告写入指定路径")
    retention = media_commands.add_parser("retention", help="估算介质容量和更新包保留代数")
    retention.add_argument("path", type=Path, help="介质目录")
    retention.add_argument("--budget-mb", type=float, required=True, help="介质总预算大小（MiB，按 1024*1024 字节换算）")
    retention.add_argument("--reserve-pct", type=float, default=15.0, help="预留空间百分比（0-100，默认 15）")
    retention.add_argument("--json", action="store_true", help="输出结构化 JSON")
    retention.add_argument("--json-out", type=Path, metavar="PATH", help="将结构化 JSON 报告写入指定路径")
    retention.add_argument("--md-out", type=Path, metavar="PATH", help="将 Markdown 报告写入指定路径")
    verify = media_commands.add_parser("verify", help="只读深度校验介质标记、READY 清单、SHA-256 与 Git bundle")
    verify.add_argument("path", type=Path, help="介质目录")
    verify.add_argument("--json", action="store_true", help="输出结构化 JSON")
    verify.add_argument("--json-out", type=Path, metavar="PATH", help="将结构化 JSON 报告写入指定路径")
    verify.add_argument("--md-out", type=Path, metavar="PATH", help="将 Markdown 报告写入指定路径")
    verify.add_argument("--skip-git-bundle-check", action="store_true", help="跳过 git bundle list-heads 检查")
    audit_bundles = media_commands.add_parser("audit-bundles", help="审计 Git bundle 与 LFS 引用")
    audit_bundles.add_argument("path", type=Path, help="更新包目录")
    audit_bundles.add_argument("--json", action="store_true", help="输出结构化 JSON")
    audit_bundles.add_argument("--json-out", type=Path, metavar="PATH", help="将结构化 JSON 报告写入指定路径")
    audit_bundles.add_argument("--md-out", type=Path, metavar="PATH", help="将 Markdown 报告写入指定路径")
    prune = media_commands.add_parser("prune", help="清理介质上的旧包、旧回执和残留暂存目录")
    prune.add_argument("path", type=Path, help="已初始化的介质目录")
    prune.add_argument("--keep-packages", type=int, default=2, metavar="N", help="每个根仓库保留的就绪代数（默认 2）")
    prune.add_argument("--budget-mb", type=float, metavar="FLOAT", help="按介质总预算（MiB）自动计算保留代数")
    prune.add_argument("--reserve-pct", type=float, default=15.0, metavar="FLOAT", help="预算预留百分比（默认 15）")
    prune.add_argument("--keep-receipts", type=int, default=10, metavar="N", help="保留的最近回执份数（默认 10）")
    prune.add_argument("--clean-staging", action="store_true", help="一并清理残留的 pkg-*.partial 暂存目录")
    prune.add_argument("--dry-run", action="store_true", help="预览清理列表与预计释放空间")
    prune.add_argument("--md-out", type=Path, metavar="PATH", help="将清理预览写入 Markdown 文件（须同时指定 --dry-run）")
    prune.add_argument("--json", action="store_true", help="输出结构化 JSON")
    prune.add_argument("--json-out", type=Path, metavar="PATH", help="将结构化 JSON 报告写入指定路径")
    diff = media_commands.add_parser("diff", help="比较两个离线更新包")
    diff.add_argument("pkg_a", type=Path, help="更新包 A 的目录")
    diff.add_argument("pkg_b", type=Path, help="更新包 B 的目录")
    diff.add_argument("--json", action="store_true", help="输出结构化 JSON")
    diff.add_argument("--json-out", type=Path, metavar="PATH", help="将结构化 JSON 报告写入指定路径")
    diff.add_argument("--md-out", type=Path, metavar="PATH", help="将 Markdown 报告写入指定路径")
    return parser


def _action_item(args: argparse.Namespace, argv: list[str]) -> dict[str, Any]:
    env = {}
    for entry in args.env:
        key, separator, value = entry.partition("=")
        if not separator or not key:
            raise SyncError("--env 必须使用 KEY=VALUE 形式", 2)
        env[key] = value
    item = {"name": args.name, "argv": argv, "cwd": args.cwd, "timeout": args.timeout, "env": env}
    if args.user is not None:
        item["user"] = args.user
    return item


def _write_md_out(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _format_package_preview_markdown(plan_text: str) -> str:
    lines = ["# 打包预览", ""]
    lines.extend(f"    {line}" for line in plan_text.splitlines())
    return "\n".join(lines) + "\n"


def _profile_command(args: argparse.Namespace, argv: list[str]) -> int:
    command = args.profile_command
    if command == "init":
        init_profile(args.repo, args.template, non_interactive=args.non_interactive)
        return 0
    path, profile = existing_profile(args.repo)
    if command == "simulate":
        report = simulate_deployment(profile, fail_phase=args.fail_phase, fail_action=args.fail_action)
        if args.md_out is not None:
            lines = ["# Deployment Simulation Report", ""]
            lines.extend(f"    {line}" for line in format_simulation_report(report).splitlines())
            _write_md_out(args.md_out, "\n".join(lines) + "\n")
        if args.json:
            print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        else:
            print(format_simulation_report(report))
        if args.json_out is not None:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return 0 if report.ok else 1
    if command == "set":
        settings = {field: getattr(args, field) for field in EDITABLE_FIELDS if getattr(args, field) is not None}
        if args.from_target_json is not None:
            if args.target_id is not None or args.pairing_token is not None:
                raise SyncError("--from-target-json 不能与 --target-id 或 --pairing-token 同用", 2)
            settings.update(load_pairing_json(args.from_target_json))
        set_profile(path, profile, settings)
    elif command == "add-action":
        add_action(path, profile, args.phase, _action_item(args, argv))
    elif command == "remove-action":
        remove_action(path, profile, args.phase, name=args.name, index=args.index)
    else:
        if command != "validate":
            require_valid_profile(profile)
        preview = StringIO() if args.json or args.json_out is not None or args.md_out is not None else None
        payload: dict[str, Any] = {"path": str(path)}
        try:
            with redirect_stdout(preview) if preview is not None else nullcontext():
                if command == "show":
                    heading = "Profile 摘要"
                    show_profile(path, profile)
                    payload["profile"] = profile
                elif command == "validate":
                    heading = "Profile 校验"
                    validate_profile(path, profile)
                    payload["ok"] = True
                else:
                    heading = "Profile 动作"
                    print(f"Profile 动作：{path}")
                    actions = normalized_actions(profile)
                    print_actions(actions)
                    payload["actions"] = actions
        finally:
            report_text = preview.getvalue() if preview is not None else None
            if report_text is not None and not args.json:
                print(report_text, end="")
        if args.md_out is not None and report_text is not None:
            lines = [f"# {heading}", ""]
            lines.extend(f"    {line}" for line in report_text.splitlines())
            _write_md_out(args.md_out, "\n".join(lines) + "\n")
        if args.json or args.json_out is not None:
            if command != "list-actions":
                payload["text"] = report_text
            json_text = json.dumps(payload, ensure_ascii=False, indent=2)
            if args.json:
                print(json_text)
            if args.json_out is not None:
                args.json_out.parent.mkdir(parents=True, exist_ok=True)
                args.json_out.write_text(json_text + "\n", encoding="utf-8")
    return 0


def _bundle_mode(manifest: dict[str, Any]) -> str:
    kinds = set()
    for node in manifest.get("repositories") or []:
        for bundle in node.get("bundles") or []:
            kinds.add(bundle.get("kind"))
    modes = [label for kind, label in (("full", "全量"), ("incremental", "增量")) if kind in kinds]
    return " + ".join(modes) or "无 bundle"


def _inspect_media(path: Path, *, md_out: Path | None = None, json_output: bool = False, json_out: Path | None = None) -> None:
    lines = ["# Media Inspection Report", ""]

    def print_line(line: str) -> None:
        if not json_output:
            print(line)
        if md_out is not None:
            lines.extend(f"    {part}" for part in line.split("\n"))

    mount = media_mountpoint(path)
    marker = read_media_marker(mount)
    filesystem = marker.get("filesystem", "unknown")
    root = media_root(mount)
    print_line(f"更新介质：{mount}")
    print_line(f"  media.json · {marker['schema']} · media_id={marker['media_id']} · filesystem={filesystem}")
    print_line("待更新包（inbox/）")
    packages = [package for package in sorted((root / "inbox").glob("pkg-*")) if package.is_dir()]
    package_reports = []
    if not packages:
        print_line("  无")
    for package in packages:
        try:
            manifest = load_json(package / "manifest.json")
            if not isinstance(manifest, dict) or manifest.get("schema") != "manifest-v1":
                raise ValueError("invalid manifest")
            mode = _bundle_mode(manifest)
        except (OSError, ValueError, AttributeError, TypeError):
            print_line(f"  {package.name} · 无法读取包清单")
            package_reports.append({
                "id": package.name,
                "generation": None,
                "target_commit": None,
                "mode": None,
                "ready": None,
                "status": "unreadable_manifest",
            })
            continue
        package_id = manifest.get("package_id", package.name)
        ready = (package / "READY.json").is_file()
        package_reports.append({
            "id": package_id,
            "generation": manifest.get("generation"),
            "target_commit": manifest.get("target_commit"),
            "mode": mode,
            "ready": ready,
            "status": "ready" if ready else "not_ready",
        })
        ready_label = "就绪" if ready else "未就绪"
        print_line(f"  {package_id} · 第 {manifest.get('generation', '?')} 代 · {manifest.get('target_commit', '?')} · {mode} · {ready_label}")
    print_line("历史回执（results/）")
    history = sorted(
        receipts(mount),
        key=lambda item: item["finished_at"] if type(item.get("finished_at")) is int else 0,
        reverse=True,
    )
    if not history:
        print_line("  无")
    for item in history:
        print_line(f"  {item.get('package_id', '?')} · 第 {item.get('generation', '?')} 代 · 目标 {item.get('target_id', '?')} · {item.get('status', '?')} · 事务 {item.get('transaction_id', '?')}")
        actions = action_reports(item)
        failed = [action for action in actions if action.get("status") != "success"]
        if actions:
            print_line(f"    动作 {len(actions)} 项 · 成功 {len(actions) - len(failed)} · 失败 {len(failed)}")
        for action in failed:
            print_line(f"      {format_action_report(action)}")
        for field in ("message", "rollback_actions_error"):
            detail = one_line(item.get(field), tail=True)
            if detail:
                print_line(f"    {detail}")

    if md_out is not None:
        _write_md_out(md_out, "\n".join(lines) + "\n")

    if json_output or json_out is not None:
        payload = {
            "mount": str(mount),
            "marker": {
                "schema": marker["schema"],
                "media_id": marker["media_id"],
                "filesystem": filesystem,
            },
            "packages": package_reports,
            "receipts": history,
        }
        report = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        if json_output:
            stdout_buffer = getattr(sys.stdout, "buffer", None)
            if stdout_buffer is None:
                sys.stdout.write(report)
            else:
                stdout_buffer.write(report.encode("utf-8"))
        if json_out is not None:
            json_out.parent.mkdir(parents=True, exist_ok=True)
            json_out.write_text(report, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    action_argv: list[str] = []
    if raw[:2] == ["profile", "add-action"] and "--" in raw:
        separator = raw.index("--")
        raw, action_argv = raw[:separator], raw[separator + 1:]
    parser = _parser()
    try:
        args = parser.parse_args(raw or ["tui"])
        if args.command == "profile" and args.profile_command == "add-action" and not action_argv:
            parser.error("profile add-action 需要在 -- 后提供动作命令")
    except SystemExit as exc:
        return int(exc.code or 0)
    try:
        if args.command == "tui":
            from repo_offline_sync.tui_host import run_host_tui

            return run_host_tui()
        if args.command == "package":
            if args.md_out is not None and not args.dry_run:
                raise SyncError("--md-out 必须与 --dry-run 一起使用", 2)
            if args.json_out is not None and not args.dry_run:
                raise SyncError("--json-out 必须与 --dry-run 一起使用", 2)
            if args.json and not args.dry_run:
                raise SyncError("--json 必须与 --dry-run 一起使用", 2)

            preview = StringIO() if args.json or args.md_out is not None or args.json_out is not None else None
            try:
                with redirect_stdout(preview) if preview is not None else nullcontext():
                    package_repository(
                        args.repo, media=args.media, full=args.full, dry_run=args.dry_run, no_prompt=args.no_prompt,
                    )
            finally:
                plan_text = preview.getvalue() if preview is not None else None
                if plan_text is not None and not args.json:
                    print(plan_text, end="")
            if plan_text is not None:
                if args.md_out is not None:
                    _write_md_out(args.md_out, _format_package_preview_markdown(plan_text))
                if args.json or args.json_out is not None:
                    report = {
                        "repo": str(args.repo),
                        "media": str(args.media) if args.media else None,
                        "dry_run": True,
                        "plan_text": plan_text,
                    }
                    json_text = json.dumps(report, ensure_ascii=False, indent=2)
                    if args.json:
                        print(json_text)
                    if args.json_out is not None:
                        args.json_out.parent.mkdir(parents=True, exist_ok=True)
                        args.json_out.write_text(json_text + "\n", encoding="utf-8")
        elif args.command == "doctor":
            from repo_offline_sync.doctor_host import doctor

            json_report = StringIO() if args.json_out is not None else None
            with redirect_stdout(json_report) if json_report is not None and args.json else nullcontext():
                exit_code = doctor(
                    args.repo, args.media, json_output=args.json, deep_media=args.deep_media, md_out=args.md_out,
                )
            if json_report is not None:
                if args.json:
                    print(json_report.getvalue(), end="")
                else:
                    with redirect_stdout(json_report):
                        doctor(args.repo, args.media, json_output=True, deep_media=args.deep_media, md_out=None)
                args.json_out.parent.mkdir(parents=True, exist_ok=True)
                args.json_out.write_text(json_report.getvalue(), encoding="utf-8")
            return exit_code
        elif args.command == "profile":
            return _profile_command(args, action_argv)
        elif args.media_command == "inspect":
            _inspect_media(args.path, md_out=args.md_out, json_output=args.json, json_out=args.json_out)
        elif args.media_command == "stats":
            report = analyze_media_receipts(args.path)
            if args.json:
                print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(format_receipt_analytics(report))
            if args.md_out is not None:
                def action_label(phase: str, name: str) -> str:
                    label = " ".join(f"{phase} / {name}".splitlines())
                    fence = "`"
                    while fence in label:
                        fence += "`"
                    return f"{fence} {label} {fence}"

                lines = [
                    "# Media Receipt Statistics",
                    "",
                    f"- Total receipts: {report.total}",
                    f"- Succeeded: {report.succeeded}",
                    f"- Failed: {report.failed}",
                    f"- Rolled back: {report.rolled_back}",
                    f"- Other: {report.other}",
                    f"- Success rate: {report.success_rate_pct:.2f}%",
                    "",
                    "## Top flaky actions",
                    "",
                ]
                flaky_actions = sorted(
                    report.flaky_actions, key=lambda action: action.failure_rate_pct, reverse=True
                )[:5]
                for action in flaky_actions:
                    lines.append(
                        f"- {action_label(action.phase, action.name)} — "
                        f"{action.failures}/{action.runs} failed ({action.failure_rate_pct:.2f}%)"
                    )
                if not flaky_actions:
                    lines.append("No flaky actions recorded.")

                lines.extend(["", "## Slowest actions by p95 latency", ""])
                slowest_actions = sorted(
                    (action for action in report.action_stats.values() if action.p95_duration_s is not None),
                    key=lambda action: action.p95_duration_s or 0.0,
                    reverse=True,
                )[:5]
                for action in slowest_actions:
                    durations = ", ".join(
                        f"{label} {value:.3f} s"
                        for label, value in (
                            ("p50", action.p50_duration_s),
                            ("p95", action.p95_duration_s),
                            ("max", action.max_duration_s),
                        )
                        if value is not None
                    )
                    lines.append(f"- {action_label(action.phase, action.name)} — {durations}")
                if not slowest_actions:
                    lines.append("No action latency data recorded.")

                _write_md_out(args.md_out, "\n".join(lines) + "\n")
            if args.json_out is not None:
                args.json_out.parent.mkdir(parents=True, exist_ok=True)
                args.json_out.write_text(json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return 0
        elif args.media_command == "retention":
            if not math.isfinite(args.budget_mb) or args.budget_mb < 0:
                raise SyncError("--budget-mb 必须为非负有限数值", 2)
            if not math.isfinite(args.reserve_pct) or not 0 <= args.reserve_pct <= 100:
                raise SyncError("--reserve-pct 必须在 0 到 100 之间", 2)
            try:
                total_budget_bytes = int(args.budget_mb * 1024 * 1024)
            except OverflowError as exc:
                raise SyncError("--budget-mb 超出可计算范围", 2) from exc
            try:
                plan = plan_retention(args.path, total_budget_bytes=total_budget_bytes, reserve_pct=args.reserve_pct)
            except ValueError as exc:
                raise SyncError(str(exc), 2) from exc
            if args.md_out is not None:
                lines = ["# Media Retention Plan", ""]
                lines.extend(f"    {line}" for line in format_retention_plan(plan).splitlines())
                _write_md_out(args.md_out, "\n".join(lines) + "\n")
            if args.json:
                print(json.dumps(plan.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(format_retention_plan(plan))
            if args.json_out is not None:
                args.json_out.parent.mkdir(parents=True, exist_ok=True)
                args.json_out.write_text(json.dumps(plan.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return 0
        elif args.media_command == "verify":
            report = verify_media(args.path, check_git_bundles=not args.skip_git_bundle_check)
            if args.md_out is not None:
                status = "PASS" if report.ok else "FAIL"
                lines = [
                    "# Media Verification Report",
                    "",
                    f"**Overall status** — {status}",
                    "",
                    f"**Packages checked** — {report.packages_checked}",
                    "",
                    "## Errors and warnings",
                    "",
                ]
                for finding in report.findings:
                    message = " ".join(finding.message.splitlines())
                    lines.append(f"- **{finding.severity.capitalize()}** ({finding.scope}, `{finding.code}`) — {message}")
                if not report.findings:
                    lines.append("No errors or warnings.")
                _write_md_out(args.md_out, "\n".join(lines) + "\n")
            if args.json:
                print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(format_verification_report(report))
            if args.json_out is not None:
                args.json_out.parent.mkdir(parents=True, exist_ok=True)
                args.json_out.write_text(json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return 0 if report.ok else 8
        elif args.media_command == "audit-bundles":
            report = audit_package_bundles(args.path)
            if args.md_out is not None:
                status = "PASS" if report.ok else "FAIL"
                lines = [
                    "# Bundle Audit Report",
                    "",
                    f"- Overall status: {status}",
                    "",
                    "## Audit details",
                    "",
                ]
                lines.extend(f"    {line}" for line in format_bundle_audit(report).splitlines())
                _write_md_out(args.md_out, "\n".join(lines) + "\n")
            if args.json:
                print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(format_bundle_audit(report))
            if args.json_out is not None:
                args.json_out.parent.mkdir(parents=True, exist_ok=True)
                args.json_out.write_text(json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return 0 if report.ok else 8
        elif args.media_command == "diff":
            report = diff_packages(args.pkg_a, args.pkg_b)
            if args.md_out is not None:
                _write_md_out(args.md_out, format_package_diff_markdown(report))
            if args.json:
                print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(format_package_diff_text(report))
            if args.json_out is not None:
                args.json_out.parent.mkdir(parents=True, exist_ok=True)
                args.json_out.write_text(json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        else:
            from repo_offline_sync.media_maintenance import format_prune_payload, prune_media

            if args.md_out is not None and not args.dry_run:
                raise SyncError("--md-out 必须与 --dry-run 一起使用", 2)
            if args.json_out is not None and not args.dry_run:
                raise SyncError("--json-out 必须与 --dry-run 一起使用", 2)

            keep_packages = args.keep_packages
            if args.budget_mb is not None:
                if not math.isfinite(args.budget_mb) or args.budget_mb < 0:
                    raise SyncError("--budget-mb 必须为非负有限数值", 2)
                if not 0 <= args.reserve_pct <= 100:
                    raise SyncError("--reserve-pct 必须在 0 到 100 之间", 2)
                try:
                    total_budget_bytes = int(args.budget_mb * 1024 * 1024)
                except OverflowError as exc:
                    raise SyncError("--budget-mb 超出可计算范围", 2) from exc
                try:
                    plan = plan_retention(args.path, total_budget_bytes=total_budget_bytes, reserve_pct=args.reserve_pct)
                except ValueError as exc:
                    raise SyncError(str(exc), 2) from exc

                keep_packages = plan.recommended_keep_packages
                if keep_packages is None:
                    keep_packages = 1
                    print("警告：预算不足以让每个根仓库保留 1 代就绪更新包，仍按保留 1 代清理。", file=sys.stderr)
                else:
                    print(
                        f"预算规划建议每个根仓库保留 {keep_packages} 代就绪更新包。",
                        file=sys.stderr if args.json else sys.stdout,
                    )

            markdown_buffer = StringIO() if args.md_out is not None else None
            with redirect_stdout(markdown_buffer) if markdown_buffer is not None else nullcontext():
                preview = prune_media(
                    args.path, keep_packages=keep_packages, keep_receipts=args.keep_receipts,
                    clean_staging=args.clean_staging, dry_run=args.dry_run,
                    quiet=args.json and markdown_buffer is None,
                )
            if markdown_buffer is not None:
                plan_text = markdown_buffer.getvalue()
                if not args.json:
                    print(plan_text, end="")
                lines = ["# 介质清理预览", ""]
                lines.extend(f"    {line}" for line in plan_text.splitlines())
                _write_md_out(args.md_out, "\n".join(lines) + "\n")
            if args.json or args.json_out is not None:
                payload = format_prune_payload(
                    preview, dry_run=args.dry_run, keep_packages=keep_packages,
                    keep_receipts=args.keep_receipts, clean_staging=args.clean_staging,
                )
                json_text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
                if args.json:
                    stdout_buffer = getattr(sys.stdout, "buffer", None)
                    if stdout_buffer is None:
                        sys.stdout.write(json_text)
                    else:
                        stdout_buffer.write(json_text.encode("utf-8"))
                if args.json_out is not None:
                    args.json_out.parent.mkdir(parents=True, exist_ok=True)
                    args.json_out.write_text(json_text, encoding="utf-8")
    except (SyncError, OSError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return getattr(exc, "exit_code", 8)
    except (EOFError, KeyboardInterrupt):
        print("\n操作已取消。", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
