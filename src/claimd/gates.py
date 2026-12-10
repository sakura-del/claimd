from __future__ import annotations

import fnmatch
import os
import subprocess
from pathlib import Path, PurePosixPath

from .config import Config

HANDOFF_FILES = {".claimd-handoff.md", ".claimd-feedback.md"}


def _run(command: str, cwd: Path, env: dict[str, str]) -> tuple[int, str]:
    result = subprocess.run(
        command,
        cwd=cwd,
        env=env,
        shell=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    output = "\n".join(part for part in (result.stdout.strip(), result.stderr.strip()) if part)
    return result.returncode, output


def _git_diff(wt_path: Path, base_ref: str, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "core.quotepath=false", "diff", f"{base_ref}...HEAD", *extra],
        cwd=wt_path,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )


def _matches_protected_path(path: str, patterns: list[str]) -> bool:
    posix = PurePosixPath(path)
    for pattern in patterns:
        normalized = pattern.replace("\\", "/")
        if normalized.endswith("/") and path.startswith(normalized):
            return True
        if fnmatch.fnmatch(path, normalized) or posix.match(normalized):
            return True
    return False


def run_quality_and_escalation_gates(
    cfg: Config,
    wt_path: Path,
    allow_flags: list[str],
    env: dict[str, str] | None = None,
) -> tuple[int, str]:
    """Run deterministic repository gates. 42 means human escalation, 10 means no changes."""
    gate_env = dict(os.environ if env is None else env)
    changed = _git_diff(wt_path, cfg.base_ref, "--name-only")
    if changed.returncode != 0:
        return changed.returncode or 1, changed.stderr.strip() or changed.stdout.strip()
    files = [line.strip() for line in changed.stdout.splitlines() if line.strip()]
    files = [path for path in files if PurePosixPath(path).name not in HANDOFF_FILES]
    if not files:
        return 10, "ERR_NO_CHANGES: no effective changes on this branch"

    if len(files) > cfg.max_changed_files and "allow:large-diff" not in allow_flags:
        listing = "\n".join(f"- {path}" for path in files)
        return 42, (
            f"ESCALATION: changed file count ({len(files)}) exceeds limit "
            f"({cfg.max_changed_files}). Add allow:large-diff to proceed.\n{listing}"
        )

    ci_protected = [path for path in files if _matches_protected_path(path, cfg.ci_protected_paths)]
    if ci_protected and "allow:ci" not in allow_flags:
        # 仅 allow:docs / allow:large-diff 不可绕过；必须显式 allow:ci。
        listing = "\n".join(f"- {path}" for path in ci_protected)
        return 42, (
            "ESCALATION: CI/workflow paths changed. Add allow:ci to proceed.\n" + listing
        )

    protected = [path for path in files if _matches_protected_path(path, cfg.protected_paths)]
    if protected and "allow:docs" not in allow_flags:
        listing = "\n".join(f"- {path}" for path in protected)
        return 42, (
            "ESCALATION: protected paths changed. Add allow:docs to proceed.\n" + listing
        )

    nix_files = [path for path in files if path.endswith(".nix")]
    if cfg.nix_hash_check and nix_files and "allow:nix" not in allow_flags:
        diff = _git_diff(wt_path, cfg.base_ref, "--unified=0", "--", *nix_files)
        added = "\n".join(
            line for line in diff.stdout.splitlines() if line.startswith("+") and not line.startswith("+++")
        )
        if not any(marker in added for marker in ("sha256", "hash", "narHash")):
            return 42, "ESCALATION: .nix changes need a hash update or allow:nix"

    for command in (cfg.custom_script, cfg.test_cmd, cfg.docs_cmd):
        if not command.strip():
            continue
        code, output = _run(command, wt_path, gate_env)
        if code != 0:
            return code, output
    return 0, f"All gates passed ({len(files)} changed files)."
