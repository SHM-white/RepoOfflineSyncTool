"""Git, recursive submodule, LFS and bundle operations."""

from __future__ import annotations

import configparser
import hashlib
import os
import re
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable

from repo_offline_sync.core import SyncError, hash_file, run, safe_relative

_LFS = re.compile(
    rb"^version https://git-lfs.github.com/spec/v1\n"
    rb"oid sha256:([0-9a-f]{64})\n"
    rb"size ([0-9]+)\n?$"
)
_LOCAL_GIT_ENV = {
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_ALLOW_PROTOCOL": "",
    "GIT_TERMINAL_PROMPT": "0",
    **{key: "0" for key in (
        "GIT_TRACE", "GIT_TRACE_SETUP", "GIT_TRACE_PACKET", "GIT_TRACE_PACK_ACCESS",
        "GIT_TRACE_PERFORMANCE", "GIT_TRACE_FSMONITOR", "GIT_TRACE_SHALLOW",
        "GIT_TRACE_CURL", "GIT_TRACE2", "GIT_TRACE2_EVENT", "GIT_TRACE2_PERF",
    )},
}


def _run_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return run(["git", "-C", str(repo), *args], check=check, encoding="utf-8")


def git(repo: Path, *args: str, check: bool = True) -> str:
    return _read_git(repo, *args, check=check).stdout.strip()


def _read_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return run(["git", "-C", str(repo), *args], check=check, encoding="utf-8", env=_LOCAL_GIT_ENV)


def read_only_worktree_status(repo: Path) -> tuple[int, int]:
    """Count definite changes and entries needing manual filter verification."""
    config = _read_git(repo, "config", "--name-only", "-z", "--get-regexp", r"^filter\..+\.(clean|process)$", check=False)
    if config.returncode not in (0, 1):
        raise SyncError("无法读取 Git 过滤器配置")
    drivers = {key.rsplit(".", 1)[0] for key in config.stdout.split("\0") if key}
    options = ["-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false"]
    for driver in sorted(drivers):
        options.extend(("-c", f"{driver}.clean=", "-c", f"{driver}.process=", "-c", f"{driver}.required=false"))
    status = _read_git(
        repo, *options, "status", "--porcelain=v1", "-z", "--no-renames",
        "--untracked-files=all", "--ignore-submodules=dirty",
    ).stdout
    definite = uncertain = 0
    for entry in status.split("\0"):
        if not entry:
            continue
        if entry.startswith(" M ") and drivers:
            attr = _read_git(repo, "check-attr", "-z", "filter", "--", entry[3:]).stdout.split("\0")
            if len(attr) == 4 and f"filter.{attr[2]}" in drivers:
                uncertain += 1
                continue
        definite += 1
    return definite, uncertain


def repository_source(repo: Path) -> tuple[Path, Path, str]:
    """Resolve profile identity without requiring a clean, committed checkout."""
    repo = repo.expanduser().resolve()
    if not repo.exists():
        raise SyncError(f"repository does not exist: {repo}", 2)
    if git(repo, "rev-parse", "--is-inside-work-tree", check=False) != "true":
        raise SyncError(f"not a Git work tree: {repo}", 2)
    top = Path(git(repo, "rev-parse", "--show-toplevel")).resolve()
    common = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    remote = git(repo, "remote", "get-url", "origin", check=False) or f"local:{common}"
    return top, common, remote


def repository_facts(repo: Path, *, read_only: bool = False) -> dict[str, Any]:
    repo, common, remote = repository_source(repo)
    if git(repo, "rev-parse", "--is-shallow-repository") == "true":
        raise SyncError("shallow repositories are not supported")
    if read_only:
        dirty, filter_checks = read_only_worktree_status(repo)
    else:
        dirty = _run_git(repo, "--no-optional-locks", "status", "--porcelain=v1", "--untracked-files=all").stdout.strip()
        filter_checks = 0
    if dirty:
        raise SyncError("source repository is dirty; commit/stash/remove local changes before packaging")
    commit = git(repo, "rev-parse", "HEAD")
    object_format = git(repo, "rev-parse", "--show-object-format")
    if object_format not in {"sha1", "sha256"}:
        raise SyncError(f"unsupported Git object format: {object_format}")
    facts = {"path": repo, "commit": commit, "common_git_dir": common, "remote": remote, "object_format": object_format}
    if read_only:
        facts["filter_checks"] = filter_checks
    return facts


def _gitmodules(repo: Path, commit: str) -> list[tuple[str, str]]:
    raw = git(repo, "show", f"{commit}:.gitmodules", check=False)
    if not raw:
        return []
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(raw)
    except configparser.Error as exc:
        raise SyncError(f"invalid .gitmodules in {repo}") from exc
    result: list[tuple[str, str]] = []
    for section in parser.sections():
        if not section.startswith('submodule "'):
            continue
        path = parser.get(section, "path", fallback="")
        url = parser.get(section, "url", fallback="")
        if "\\" in path or PurePosixPath(path).is_absolute():
            raise SyncError(f"unsafe POSIX submodule path: {path!r}")
        safe_relative(path)
        result.append((path, url))
    return result


def _gitlink(repo: Path, commit: str, subpath: str) -> str:
    line = git(repo, "ls-tree", commit, "--", subpath)
    if not line:
        raise SyncError(f"missing committed submodule gitlink: {subpath}")
    meta = line.split("\t", 1)[0].split()
    if len(meta) < 3 or meta[0] != "160000" or meta[1] != "commit":
        raise SyncError(f"not a submodule gitlink: {subpath}")
    return meta[2]


def _child_id(root_repo_id: str, relative_path: str) -> str:
    return hashlib.sha256(f"{root_repo_id}\0{relative_path}".encode()).hexdigest()[:32]


def discover_graph(
    root: Path,
    root_repo_id: str,
    *,
    root_facts: dict[str, Any] | None = None,
    inspect_repository: Callable[[Path], dict[str, Any]] = repository_facts,
) -> list[dict[str, Any]]:
    """Return parent-first exact repository graph; local submodules must be present."""
    facts = inspect_repository(root) if root_facts is None else root_facts
    graph: list[dict[str, Any]] = []

    def visit(facts: dict[str, Any], relative: str, parent_id: str | None, expected: str, url: str) -> None:
        repo = facts["path"]
        if facts["commit"] != expected:
            raise SyncError(
                f"submodule {relative} is not checked out at committed gitlink "
                f"{expected} (found {facts['commit']})"
            )
        repo_id = root_repo_id if parent_id is None else _child_id(root_repo_id, relative)
        graph.append(
            {
                "repo_id": repo_id,
                "parent_repo_id": parent_id,
                "relative_path": relative,
                "target_commit": expected,
                "remote": url or facts["remote"],
                "source_path": str(repo),
                "common_git_dir": str(facts["common_git_dir"]),
                "object_format": facts["object_format"],
            }
        )
        for child_path, child_url in _gitmodules(repo, expected):
            child_rel = child_path if relative == "." else f"{relative}/{child_path}"
            child_commit = _gitlink(repo, expected, child_path)
            child = (repo / child_path).resolve()
            if not (child / ".git").exists():
                raise SyncError(f"required submodule is not initialized locally: {child_rel}")
            visit(inspect_repository(child), child_rel, repo_id, child_commit, child_url)

    visit(facts, ".", None, facts["commit"], facts["remote"])
    return graph


def _tree_blobs(repo: Path, commit: str) -> Iterable[tuple[str, str, int]]:
    raw = _read_git(repo, "ls-tree", "-r", "-l", "-z", commit).stdout
    for entry in raw.split("\0"):
        if not entry or "\t" not in entry:
            continue
        left, path = entry.split("\t", 1)
        fields = left.split()
        if len(fields) == 4 and fields[1] == "blob":
            if not fields[3].isascii() or not fields[3].isdecimal():
                raise SyncError(f"missing local Git blob {fields[2]} for {repo}/{path}")
            yield fields[2], path, int(fields[3])


def discover_lfs(graph: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Find exact-target LFS pointers and verify local object bytes."""
    found: list[dict[str, Any]] = []
    for node in graph:
        repo = Path(node["source_path"])
        common = Path(node["common_git_dir"])
        for blob, file_path, blob_size in _tree_blobs(repo, node["target_commit"]):
            if blob_size > 1024:
                continue
            raw = subprocess.run(
                ["git", "-C", str(repo), "cat-file", "blob", blob],
                env={**os.environ, **_LOCAL_GIT_ENV},
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            if raw.returncode != 0:
                raise SyncError(f"cannot read local Git blob {blob} for {repo}/{file_path}")
            match = _LFS.fullmatch(raw.stdout)
            if match is None:
                continue
            oid = match.group(1).decode()
            size = int(match.group(2))
            object_path = common / "lfs" / "objects" / oid[:2] / oid[2:4] / oid
            if not object_path.is_file():
                raise SyncError(f"missing Git LFS object {oid} for {node['relative_path']}/{file_path}")
            digest = hash_file(object_path)
            if digest["sha256"] != oid or digest["size"] != size:
                raise SyncError(f"invalid Git LFS object {oid}")
            found.append(
                {
                    "repo_id": node["repo_id"],
                    "repo_path": node["relative_path"],
                    "file": file_path,
                    "oid": oid,
                    "size": size,
                    "source_object": str(object_path),
                }
            )
    return found


def is_ancestor(repo: Path, base: str, target: str) -> bool:
    result = _read_git(repo, "merge-base", "--is-ancestor", base, target, check=False)
    return result.returncode == 0


def create_bundle(repo: Path, target: str, destination: Path, base: str | None) -> dict[str, Any] | None:
    """Create one indivisible bundle. HEAD must equal the exact target revision."""
    head = git(repo, "rev-parse", "HEAD")
    if head != target:
        raise SyncError(f"bundle source HEAD changed while packaging: {repo}")
    if base == target:
        return None
    destination.parent.mkdir(parents=True, exist_ok=True)
    args = ["bundle", "create", str(destination)]
    kind = "full"
    if base and is_ancestor(repo, base, target):
        args.extend([f"^{base}", "HEAD"])
        kind = "incremental"
    else:
        args.append("HEAD")
        base = None
    _run_git(repo, *args)
    _run_git(repo, "bundle", "verify", str(destination))
    info = hash_file(destination)
    info.update({"kind": kind, "base_commit": base, "target_commit": target})
    return info


def create_full_bundle(repo: Path, target: str, destination: Path) -> dict[str, Any]:
    result = create_bundle(repo, target, destination, None)
    if result is None:
        raise SyncError("internal error creating full bundle")
    return result
