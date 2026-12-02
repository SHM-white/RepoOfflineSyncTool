"""User-mode demonstration of offline packages, deployment and receipts."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path


DEMO_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = DEMO_ROOT.parents[1]
SCENARIOS = {
    "01": ("01-basic-post-action", "更新后记录部署版本"),
    "02": ("02-build-and-health", "构建、激活、健康检查和持久数据"),
    "03": ("03-rollback-demo", "健康检查失败、自动回滚和告警"),
}
MARKER = ".repo-offline-sync-demo"
SYSTEM_PATH = "/usr/bin:/bin"

# Keep imports from writing bytecode into the tool checkout.
sys.dont_write_bytecode = True
sys.path.insert(0, str(PROJECT_ROOT / "src"))

if sys.platform == "linux" and sys.version_info >= (3, 10):
    from repo_offline_sync import cli, configuration, status
    from repo_offline_sync.core import atomic_json, hash_file, load_json, run
    from repo_offline_sync.gitrepo import git, repository_source
    from repo_offline_sync.media import inventory, local_copy, media_root, queue_result, replay_pending
    from repo_offline_sync.packager import build_package
    from repo_offline_sync.profile_validation import require_valid_profile


class DemoError(RuntimeError):
    """An environment or workflow error to show to the operator."""


def _mountpoints() -> set[Path]:
    lines = Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="surrogateescape")
    return {
        Path(re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), line.split()[4]))
        for line in lines.splitlines()
    }


def workspace_path(raw: Path, home: Path) -> Path:
    path = Path(os.path.abspath(raw.expanduser()))
    protected = [Path(name) for name in (
        "/etc", "/var/lib", "/usr", "/boot", "/proc", "/sys", "/dev", "/run", "/media", "/mnt",
    )]
    protected.append(home / ".config")
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    if xdg_config and Path(xdg_config).is_absolute():
        protected.append(Path(xdg_config).resolve())
    if (
        path != path.resolve()
        or PROJECT_ROOT.is_relative_to(path)
        or home.is_relative_to(path)
        or ".git" in path.parts
        or any(path.is_relative_to(protected_path) for protected_path in protected)
    ):
        raise DemoError(f"请选择独立的演示目录，当前路径不符合要求：{path}")
    local_mounts = {Path(name) for name in ("/", "/home", "/tmp", "/var/tmp")}
    for mount in _mountpoints():
        if mount.is_relative_to(path) or (path.is_relative_to(mount) and mount not in local_mounts):
            raise DemoError(f"工作目录包含挂载点或位于独立挂载上：{mount}。请改用 Linux 主目录或 /tmp 下的目录。")
    return path


def _marker_text(path: Path) -> str:
    return f"repo-offline-sync demo v1\n{os.getuid()}\n{path}\n"


def clean_workspace(path: Path, home: Path) -> None:
    workspace_path(path, home)
    if not path.exists():
        print(f"没有待清理的演示目录：{path}", flush=True)
        return
    marker = path / MARKER
    if (
        path.stat().st_uid != os.getuid()
        or marker.is_symlink()
        or not marker.is_file()
        or marker.read_text(encoding="utf-8") != _marker_text(path)
    ):
        raise DemoError(f"目录缺少匹配的演示标记，已跳过清理：{path}")
    shutil.rmtree(path)
    print(f"已清理演示目录：{path}", flush=True)


@contextmanager
def sandbox_environment(root: Path, media: Path, user: str):
    home, temp, templates = (root / name for name in ("home", "tmp", "git-templates"))
    for directory in (home, temp, templates, media):
        directory.mkdir()
    global_config = home / ".gitconfig"
    global_config.touch()
    private_env = {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(root / "xdg" / "config"),
        "XDG_CACHE_HOME": str(root / "xdg" / "cache"),
        "XDG_STATE_HOME": str(root / "xdg" / "state"),
        "XDG_DATA_HOME": str(root / "xdg" / "data"),
        "XDG_RUNTIME_DIR": str(root / "xdg" / "runtime"),
        "TMPDIR": str(temp),
        "REPO_OFFLINE_SYNC_STATE": str(root / "target-state"),
        "REPO_OFFLINE_SYNC_TARGET_CONFIG": str(root / "target.json"),
        "REPO_OFFLINE_SYNC_MEDIA": str(media),
    }
    original_environment = os.environ.copy()
    original_cwd = Path.cwd()
    try:
        os.environ.clear()
        os.environ.update(
            private_env,
            PATH=SYSTEM_PATH,
            LANG="C.UTF-8",
            USER=user,
            LOGNAME=user,
            GIT_CONFIG_GLOBAL=str(global_config),
            GIT_CONFIG_NOSYSTEM="1",
            GIT_ATTR_NOSYSTEM="1",
            GIT_TEMPLATE_DIR=str(templates),
            GIT_CEILING_DIRECTORIES=str(root.parent),
            GIT_ALLOW_PROTOCOL="file",
            GIT_TERMINAL_PROMPT="0",
        )
        os.chdir(root)
        yield private_env
    finally:
        os.chdir(original_cwd)
        os.environ.clear()
        os.environ.update(original_environment)


def step(title: str) -> None:
    print(f"\n== {title} ==", flush=True)


def summary(message: str) -> None:
    label = "\033[1;32m[结果]\033[0m" if sys.stdout.isatty() else "[结果]"
    print(f"{label} {message}", flush=True)


def commit_version(source: Path, version: str) -> str:
    (source / "version.txt").write_text(f"{version}\n", encoding="utf-8")
    if version == "v3":
        (source / "health.fail").write_text("intentional demo failure\n", encoding="utf-8")
    git(source, "add", "--all")
    git(source, "commit", "-m", f"demo {version}")
    return git(source, "rev-parse", "HEAD")


def package_version(source: Path, mount: Path, path: Path, profile: dict, base: str | None) -> Path:
    # The workspace can be outside /home/<user>. Use the existing build API
    # with the workspace's fixed destination and pair it with a local READY file.
    built, manifest = build_package(source, mount, path, profile, full_fallback=base is None)
    bundles = manifest["repositories"][0]["bundles"]
    kind = "full" if base is None else "incremental"
    if len(bundles) != 1 or bundles[0]["kind"] != kind or bundles[0]["base_commit"] != base:
        raise DemoError(f"预期得到 {kind} bundle，基准为 {base or '无'}")
    package_id = manifest["package_id"]
    package = media_root(mount) / "inbox" / f"pkg-{package_id}"
    # Moving within the demo filesystem avoids global sync and removable-media I/O.
    built.rename(package)
    atomic_json(package / "READY.json", {
        "schema": "ready-v1",
        "package_id": package_id,
        "media_id": manifest["media_id"],
        "manifest_sha256": hash_file(package / "manifest.json")["sha256"],
        "artifacts": inventory(package),
    })
    profile["generation"] = manifest["generation"]
    configuration.save_profile(path, profile)
    bundle = bundles[0]
    summary(f"第 {manifest['generation']} 代 {'全量' if base is None else '增量'} bundle，"
            f"{bundle['size']} 字节，基准 {base[:12] if base else '无'}")
    print(f"  包清单：{package / 'manifest.json'}\n  Bundle：{package / bundle['path']}")
    return package


def apply_and_replay(mount: Path, package: Path, media_id: str) -> dict:
    from repo_offline_sync.target_engine import apply_package

    local = local_copy(package, uuid.uuid4().hex)
    result = apply_package(local)
    queued = queue_result(media_id, result)
    if replay_pending(mount) != 1:
        raise DemoError(f"本次回执未写入模拟介质：{queued}")
    summary(f"{result['status']} · 激活目录：{result['active_release'] or '无'}")
    print(f"  目标回执：{configuration.target_state_root() / 'results' / queued.name}\n"
          f"  事务记录：{configuration.target_state_root() / 'transactions' / queued.name}\n"
          f"  模拟介质回执：{media_root(mount) / 'results' / queued.name}")
    return result


def show_artifacts(scenario: str, version: str, destination: Path, result: dict) -> None:
    expected = "failed-rolled-back" if version == "v3" else "success"
    if result["status"] != expected:
        raise DemoError(f"{version} 预期 {expected}，实际 {result['status']}：{result['message']}")
    if (destination / "version.txt").read_text(encoding="utf-8").strip() != ("v2" if version == "v3" else version):
        raise DemoError(f"部署软链没有指向预期版本：{destination}")
    if scenario == "01":
        record = destination / "deployment.json"
        if load_json(record)["commit"] != result["target_commit"]:
            raise DemoError(f"部署记录缺少本次提交：{record}")
        print(f"  版本部署记录：{record.resolve()}")
    elif scenario == "02":
        data = destination / "data"
        note = data / "operator-note.txt"
        log = data / "activations.jsonl"
        if version == "v1":
            note.write_text("v1 operator data\n", encoding="utf-8")
        elif note.read_text(encoding="utf-8") != "v1 operator data\n" or len(log.read_text(encoding="utf-8").splitlines()) != 2:
            raise DemoError(f"v2 未保留 v1 的用户数据和激活记录：{data}")
        else:
            summary("v2 保留了 v1 写入的用户数据，激活日志已有两条记录")
        print(f"  构建清单：{destination / 'build' / 'version.json'}\n"
              f"  激活日志：{log.resolve()}\n  用户数据：{note.resolve()}")
    elif version == "v3":
        attempted = Path(result["attempted_release"])
        warning = attempted / "rollback-alert.json"
        reports = result["actions_report"]
        if (
            not warning.is_file() or (attempted / "activation.pending").exists()
            or not any(action["phase"] == "post_rollback" and action["status"] == "success" for action in reports)
        ):
            raise DemoError("回滚告警、临时标记清理或钩子回执缺失")
        failure = next((action for action in reports if action["phase"] == "health"), {})
        if failure.get("exit_code") != 23 or "health.fail" not in failure.get("stderr_tail", ""):
            raise DemoError("健康检查回执缺少预期的模拟故障原因")
        summary("v3 健康检查退出 23，激活软链恢复到 v2，临时标记已清理")
        print(f"  失败输出：{failure['stderr_tail'].strip()}\n  回滚告警：{warning}")


def run_scenario(scenario: str, workspace: Path, user: str) -> None:
    directory, title = SCENARIOS[scenario]
    root = workspace / directory
    root.mkdir()
    source, mount, destination = (root / name for name in ("source", "media", "active"))
    step(f"场景 {scenario} · {title}")
    with sandbox_environment(root, mount, user) as private_env:
        step("初始化本地 Git 源仓库、目标机和模拟介质")
        source.mkdir()
        run(["git", "init", "--quiet", str(source)])
        git(source, "config", "user.name", "Offline Sync Demo")
        git(source, "config", "user.email", "demo@example.invalid")
        shutil.copyfile(DEMO_ROOT / directory / "app.py", source / "app.py")
        target = configuration.create_target_config()
        media_id = uuid.uuid4().hex
        (media_root(mount) / "inbox").mkdir(parents=True)
        atomic_json(media_root(mount) / "media.json", {
            "schema": "media-v1", "media_id": media_id, "filesystem": "unknown",
        })
        _, common, remote = repository_source(source)
        identity = configuration.repository_identity(common, remote)
        profile_path = configuration.profile_path(identity)
        profile = configuration.default_profile(identity, common, remote)
        template = load_json(DEMO_ROOT / directory / "profile.template.json")
        profile.update(
            template, target_id=target["target_id"], pairing_token=target["pairing_token"],
            destination=str(destination), service_user=user, service_unit="",
        )
        for actions in profile["actions"].values():
            for action in actions:
                action.update(user=user, env={**private_env, "PYTHONDONTWRITEBYTECODE": "1"})
        require_valid_profile(profile)
        configuration.save_profile(profile_path, profile)
        print(f"  源仓库：{source}\n  主机 Profile：{profile_path}\n"
              f"  目标配置：{configuration.target_config_path()}\n  模拟介质：{mount}")

        base = None
        versions = ("v1", "v2", "v3") if scenario == "03" else ("v1", "v2")
        titles = {
            "v1": "提交并首次全量打包",
            "v2": "提交并基于 v1 成功回执增量打包",
            "v3": "提交故障版本并基于 v2 成功回执增量打包",
        }
        for version in versions:
            step(f"{version} · {titles[version]}")
            commit = commit_version(source, version)
            print(f"  源提交：{commit}")
            package = package_version(source, mount, profile_path, profile, base)
            step(f"{version} · 复制到目标、应用并回写介质回执")
            result = apply_and_replay(mount, package, media_id)
            show_artifacts(scenario, version, destination, result)
            base = commit

        step("目标机状态 · status --verbose --history 3")
        if status.main(["--verbose", "--history", "3"]):
            raise DemoError("读取目标机状态失败")
        step("模拟介质 · media inspect")
        if cli.main(["media", "inspect", str(mount)]):
            raise DemoError("读取模拟介质失败")


def main() -> int:
    parser = argparse.ArgumentParser(description="在独立目录里体验 Repo Offline Sync 的三个场景")
    parser.add_argument("--scenario", choices=["all", *SCENARIOS], default="all", help="场景编号，默认 all")
    parser.add_argument("--workdir", type=Path, default=Path(".demo-workspace"), help="新的演示目录，默认 ./.demo-workspace")
    retention = parser.add_mutually_exclusive_group()
    retention.add_argument("--keep", action="store_true", help="成功后保留产物，失败时始终保留")
    retention.add_argument("--clean", action="store_true", help="清理带演示标记的整个工作目录")
    args = parser.parse_args()
    if sys.platform != "linux" or sys.version_info < (3, 10):
        parser.exit(2, "请在 Linux 或 WSL 的 Ubuntu 中使用 Python 3.10+ 和 Git。"
                       "原生 Windows 可使用 package_update.ps1 打包。\n")
    if os.geteuid() == 0:
        parser.exit(2, "请用普通 Linux 用户运行该演示。\n")

    import pwd

    created = False
    try:
        account = pwd.getpwuid(os.geteuid())
        home = Path(account.pw_dir)
        workspace = workspace_path(args.workdir, home)
        if args.clean:
            clean_workspace(workspace, home)
            return 0
        if workspace.exists():
            raise DemoError(f"工作目录已存在：{workspace}。请选择新目录，或先用 --clean 清理以前的演示。")
        if not shutil.which("git", path=SYSTEM_PATH) or not shutil.which("python3", path=SYSTEM_PATH):
            raise DemoError("需要在 /usr/bin 或 /bin 上可用的 Linux Git 和 python3。")
        workspace.mkdir(mode=0o700)
        created = True
        (workspace / MARKER).write_text(_marker_text(workspace), encoding="utf-8")
        summary(f"演示工作目录：{workspace}")
        scenarios = SCENARIOS if args.scenario == "all" else (args.scenario,)
        for scenario in scenarios:
            run_scenario(scenario, workspace, account.pw_name)
        if args.keep:
            summary(f"已保留演示产物：{workspace}")
        else:
            clean_workspace(workspace, home)
        return 0
    except (KeyError, OSError, RuntimeError, ValueError, KeyboardInterrupt) as exc:
        detail = "用户中断" if isinstance(exc, KeyboardInterrupt) else str(exc)
        print(f"演示停止：{detail}", file=sys.stderr)
        if created and workspace.exists():
            print(f"现场保留于：{workspace}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
