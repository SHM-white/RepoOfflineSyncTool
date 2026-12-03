"""Local session preferences shared by the host and target TUIs."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterable

from repo_offline_sync.configuration import state_root
from repo_offline_sync.core import atomic_json, load_json

_MAX_RECENT_REPOS = 10
_MAX_RECENT_MEDIA = 5


def _state_path() -> Path:
    return state_root() / "tui-state.json"


def _path_text(value: object) -> str | None:
    if isinstance(value, str) and value and "\0" not in value:
        try:
            value.encode("utf-8")
        except UnicodeError:
            return None
        return value
    return None


def _recent_paths(values: Iterable[object]) -> list[str]:
    result: list[str] = []
    seen: set[Path] = set()
    for value in values:
        text = _path_text(value)
        if text is None:
            continue
        try:
            path = Path(text).expanduser().resolve(strict=True)
            if not path.is_dir() or path in seen:
                continue
        except (OSError, RuntimeError, ValueError):
            continue
        seen.add(path)
        result.append(str(path))
        if len(result) == _MAX_RECENT_REPOS:
            break
    return result


def _recent_media(values: Iterable[object]) -> list[str]:
    # Keep disconnected volumes so the user can reselect them after mounting.
    paths = dict.fromkeys(path for value in values if (path := _path_text(value)) is not None)
    return list(paths)[:_MAX_RECENT_MEDIA]


@dataclass
class TuiState:
    """Remember paths without requiring an available or writable state directory."""

    recent_repos: list[str] = field(default_factory=list)
    last_repo: str | None = None
    last_media: str | None = None
    last_target_export_dir: str | None = None
    recent_media: list[str] = field(default_factory=list)
    last_media_id: str | None = None

    @classmethod
    def load(cls) -> TuiState:
        """Read saved preferences, using empty defaults if they are unreadable."""
        try:
            data = load_json(_state_path())
        except (OSError, RuntimeError, ValueError):
            return cls()
        if not isinstance(data, dict):
            return cls()
        recent = data.get("recent_repos")
        media_history = data.get("recent_media")
        return cls(
            recent_repos=_recent_paths(recent) if isinstance(recent, list) else [],
            last_repo=_path_text(data.get("last_repo")),
            last_media=_path_text(data.get("last_media")),
            last_target_export_dir=_path_text(data.get("last_target_export_dir")),
            recent_media=_recent_media(media_history) if isinstance(media_history, list) else [],
            last_media_id=_path_text(data.get("last_media_id")),
        )

    def remember_repo(self, repo: Path) -> None:
        """Move an existing repository directory to the front of the list."""
        resolved = _recent_paths((str(repo),))
        if resolved:
            self.last_repo = resolved[0]
            self.recent_repos = _recent_paths((*resolved, *self.recent_repos))

    def remember_media(self, mount: Path, media_id: str | None) -> None:
        """Remember the last volume identity and the latest explicitly used paths."""
        paths = _recent_media((str(mount), self.last_media, *self.recent_media))
        self.last_media = paths[0]
        self.last_media_id = media_id
        self.recent_media = paths

    def save(self) -> None:
        """Atomically persist preferences, pruning missing recent repositories."""
        self.recent_repos = _recent_paths(self.recent_repos)
        atomic_json(_state_path(), asdict(self))
