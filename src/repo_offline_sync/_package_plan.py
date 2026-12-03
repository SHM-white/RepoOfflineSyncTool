"""Read-only package planning shared by dry runs and publication."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from repo_offline_sync.configuration import state_root
from repo_offline_sync.core import atomic_json, load_json
from repo_offline_sync.gitrepo import discover_graph, discover_lfs, is_ancestor, repository_facts
from repo_offline_sync.media import receipts
from repo_offline_sync.profile_validation import is_portable_id
from repo_offline_sync.result_reporting import successful_generation


@dataclass(frozen=True)
class PackagePlan:
    graph: list[dict[str, Any]]
    lfs: list[dict[str, Any]]
    generation: int
    receipt_generation: int | None
    bases: dict[str, str]
    bundles: dict[str, list[str | None]]
    media_receipts: list[dict[str, Any]]


def _receipt_values(mount: Path | None, target_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    on_media = [] if mount is None else [item for item in receipts(mount) if item.get("target_id") == target_id]
    values = list(on_media)
    for path in sorted((state_root() / "receipts" / target_id).glob("*.json")):
        try:
            value = load_json(path)
        except (OSError, ValueError):
            continue
        if isinstance(value, dict) and value.get("schema") == "result-v1" and value.get("target_id") == target_id:
            values.append(value)
    return on_media, values


def save_media_receipts(target_id: str, values: list[dict[str, Any]]) -> None:
    destination = state_root() / "receipts" / target_id
    for value in values:
        transaction = value.get("transaction_id")
        if is_portable_id(transaction):
            atomic_json(destination / f"{transaction}.json", value)


def _latest_bases(values: list[dict[str, Any]], root_repo_id: str) -> tuple[int | None, dict[str, str]]:
    best_generation = None
    bases: dict[str, str] = {}
    for item in values:
        repos = item.get("installed_repositories")
        generation = successful_generation(item)
        if generation is None or not isinstance(repos, dict):
            continue
        if item.get("root_repo_id") not in (None, root_repo_id) or root_repo_id not in repos:
            continue
        if best_generation is not None and generation <= best_generation:
            continue
        candidates = {
            key: commit for key, commit in repos.items()
            if isinstance(commit, str) and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit)
        }
        if root_repo_id in candidates:
            best_generation, bases = generation, candidates
    return best_generation, bases


def plan_package(
    facts: dict[str, Any], mount: Path | None, profile: dict[str, Any], full: bool, *,
    inspect_repository: Callable[[Path], dict[str, Any]] = repository_facts,
) -> PackagePlan:
    root_id = profile["repo_id"]
    graph = discover_graph(facts["path"], root_id, root_facts=facts, inspect_repository=inspect_repository)
    lfs = discover_lfs(graph)
    media_receipts, values = _receipt_values(mount, profile["target_id"])
    receipt_generation, bases = _latest_bases(values, root_id)
    bundles: dict[str, list[str | None]] = {}
    for node in graph:
        repo_id = node["repo_id"]
        commit = node["target_commit"]
        base = bases.get(repo_id)
        jobs: list[str | None] = []
        if base and len(base) == len(commit) and base != commit and is_ancestor(Path(node["source_path"]), base, commit):
            jobs.append(base)
        if full:
            jobs.append(None)
        bundles[repo_id] = jobs
    return PackagePlan(graph, lfs, profile.get("generation", 0) + 1, receipt_generation, bases, bundles, media_receipts)
