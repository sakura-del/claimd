"""Multi-repository orchestration for claimd.

A single daemon process can supervise several repositories declared in a small
manifest (``~/.config/claimd/repos.toml`` by default).  Each repository keeps
its own ``.claimd.toml``, ``state.db`` and worktrees; the supervisor only adds
one global worker budget so the host is never oversubscribed.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

DEFAULT_MANIFEST_NAME = "repos.toml"


class MultiRepoError(ValueError):
    """Raised when the multi-repo manifest is missing or invalid."""


def default_manifest_path() -> Path:
    return Path.home() / ".config" / "claimd" / DEFAULT_MANIFEST_NAME


@dataclass(frozen=True)
class MultiRepoConfig:
    manifest_path: Path
    repo_roots: tuple[Path, ...]
    max_total_workers: int
    poll_interval_sec: int = 60


@dataclass
class WorkerBudget:
    """Mutable global worker budget shared by every repository in one tick."""

    remaining: int

    def consume(self) -> bool:
        if self.remaining <= 0:
            return False
        self.remaining -= 1
        return True


def load_multi_config(
    manifest: str | Path | None = None, env: Mapping[str, str] | None = None
) -> MultiRepoConfig:
    env = os.environ if env is None else env
    raw = manifest or env.get("CLAIMD_MULTI_CONFIG")
    path = Path(raw).expanduser() if raw else default_manifest_path()
    path = path.resolve()
    if not path.is_file():
        raise MultiRepoError(
            f"multi-repo manifest not found: {path} "
            "(create it with [[repos]] entries or pass --manifest)"
        )
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise MultiRepoError(f"invalid TOML in {path}: {exc}") from exc

    entries = data.get("repos") or []
    if not isinstance(entries, list) or not entries:
        raise MultiRepoError(f"{path} declares no [[repos]] entries")

    roots: list[Path] = []
    for index, entry in enumerate(entries, start=1):
        raw_path = entry.get("path") if isinstance(entry, dict) else None
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise MultiRepoError(f"{path}: [[repos]] entry #{index} needs a non-empty 'path'")
        root = Path(raw_path).expanduser().resolve()
        if not root.is_dir():
            raise MultiRepoError(f"{path}: repository path does not exist: {root}")
        if root not in roots:
            roots.append(root)

    raw_limit = env.get("CLAIMD_MAX_TOTAL_WORKERS", data.get("max_total_workers", 2))
    try:
        max_total_workers = int(raw_limit)
    except (TypeError, ValueError) as exc:
        raise MultiRepoError(f"max_total_workers must be an integer, got {raw_limit!r}") from exc
    if max_total_workers < 1:
        raise MultiRepoError("max_total_workers must be >= 1")

    try:
        poll_interval_sec = int(data.get("poll_interval_sec", 60))
    except (TypeError, ValueError) as exc:
        raise MultiRepoError(f"poll_interval_sec must be an integer: {exc}") from exc
    if poll_interval_sec < 1:
        raise MultiRepoError("poll_interval_sec must be >= 1")

    return MultiRepoConfig(
        manifest_path=path,
        repo_roots=tuple(roots),
        max_total_workers=max_total_workers,
        poll_interval_sec=poll_interval_sec,
    )


class MultiRepoDaemon:
    """Run one polling tick per repository while sharing a global worker budget."""

    def __init__(self, config: MultiRepoConfig):
        self.config = config
        self._repos: list[tuple[object, object]] = []
        from .config import load_config
        from .db import TaskStore

        for root in config.repo_roots:
            cfg = load_config(root)
            cfg.ensure_dirs()
            self._repos.append((cfg, TaskStore(cfg.db_path)))

    def close(self) -> None:
        for _cfg, store in self._repos:
            store.close()  # type: ignore[attr-defined]

    def tick(self, dry_run: bool = False) -> int:
        from .daemon import log, run_tick

        budget = WorkerBudget(self.config.max_total_workers)
        failures = 0
        for cfg, store in self._repos:
            try:
                run_tick(cfg, store, dry_run=dry_run, budget=budget)  # type: ignore[arg-type]
            except Exception as exc:  # one broken repo must not stop the others
                failures += 1
                log.exception("Tick failed for %s: %s", cfg.repo_root, exc)  # type: ignore[attr-defined]
        log.info(
            "Multi-repo tick done (%d repos, %d failed, %d workers left in budget)",
            len(self._repos),
            failures,
            budget.remaining,
        )
        return failures

    def run_forever(self, stop_event, dry_run: bool = False) -> None:
        from .daemon import log

        log.info(
            "claimd multi-repo daemon started (manifest=%s, repos=%d, max_total_workers=%d, poll=%ss)",
            self.config.manifest_path,
            len(self._repos),
            self.config.max_total_workers,
            self.config.poll_interval_sec,
        )
        while not stop_event.is_set():
            self.tick(dry_run=dry_run)
            stop_event.wait(self.config.poll_interval_sec)
