from __future__ import annotations

import fnmatch
import os
import posixpath
import re
import shlex
import subprocess
from pathlib import Path, PurePosixPath

from .config import Config

HANDOFF_FILES = {".claimd-handoff.md", ".claimd-feedback.md"}
CLAIMD_CONFIG_FILE = ".claimd.toml"

# 只上报规则名与文件名，绝不回显命中的密钥本身。
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("github_token", re.compile(r"ghp_[A-Za-z0-9]{20,}")),
    ("github_pat", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("openai_key", re.compile(r"sk-[A-Za-z0-9]{16,}")),
    ("aws_access_key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
)


def _run(
    command: str,
    cwd: Path,
    env: dict[str, str],
    timeout: int | None = None,
) -> tuple[int, str]:
    try:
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
            timeout=timeout if timeout and timeout > 0 else None,
        )
    except subprocess.TimeoutExpired:
        return 124, f"GATE_TIMEOUT: `{command}` exceeded {timeout}s"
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


def _is_claimd_config_path(path: str) -> bool:
    """Return True only for the repository-root ``.claimd.toml`` file.

    Only the repo-root config is loaded by ``load_config()``, so nested files
    such as ``examples/.claimd.toml`` must not match.
    """
    normalized = posixpath.normpath(path.strip().replace("\\", "/"))
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized == CLAIMD_CONFIG_FILE


def _matches_protected_path(path: str, patterns: list[str]) -> bool:
    posix = PurePosixPath(path)
    for pattern in patterns:
        normalized = pattern.replace("\\", "/")
        if normalized.endswith("/") and path.startswith(normalized):
            return True
        if fnmatch.fnmatch(path, normalized) or posix.match(normalized):
            return True
    return False


def _custom_script_paths(cfg: Config) -> list[str]:
    """Repo-relative script paths referenced by the configured gate commands.

    Gate scripts are part of the trusted computing base: if the agent can edit
    them, it can neuter every check. They therefore get the same ``allow:ci``
    protection as ``.github/``. ``custom_script``, ``test_cmd`` and
    ``docs_cmd`` may each invoke a repo-local script, so all three are scanned.
    """
    repo_root = cfg.repo_root.resolve()
    paths: list[str] = []
    seen: set[str] = set()
    for command in (cfg.custom_script, cfg.test_cmd, cfg.docs_cmd):
        for raw_token in shlex.split(command.strip(), posix=False):
            token = raw_token.strip("\"'").strip()
            if not token or token.startswith("-") or "$" in token or "%" in token:
                continue
            if (
                "/" not in token
                and "\\" not in token
                and not token.endswith((".sh", ".py", ".mjs", ".js"))
            ):
                continue  # 裸命令名（bash/python）不是仓库内脚本
            candidate = Path(token).expanduser()
            if candidate.is_absolute():
                try:
                    rel = candidate.resolve().relative_to(repo_root)
                except (ValueError, OSError):
                    continue
            else:
                rel = Path(posixpath.normpath(token.replace("\\", "/")))
            rel_str = rel.as_posix()
            while rel_str.startswith("./"):
                rel_str = rel_str[2:]
            if rel_str and rel_str != "." and rel_str not in seen:
                seen.add(rel_str)
                paths.append(rel_str)
    return paths


def _changed_line_count(wt_path: Path, base_ref: str) -> int:
    diff = _git_diff(wt_path, base_ref, "--numstat")
    if diff.returncode != 0:
        return 0
    total = 0
    for line in diff.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) != 3 or PurePosixPath(parts[2]).name in HANDOFF_FILES:
            continue
        for value in parts[:2]:
            if value.isdigit():
                total += int(value)
    return total


def _oversized_files(wt_path: Path, files: list[str], limit_kb: int) -> list[tuple[str, int]]:
    limit_bytes = limit_kb * 1024
    oversized: list[tuple[str, int]] = []
    for path in files:
        full_path = wt_path / path
        try:
            size = full_path.stat().st_size if full_path.is_file() else 0
        except OSError:
            size = 0
        if size > limit_bytes:
            oversized.append((path, size))
    return oversized


def _scan_added_secrets(wt_path: Path, base_ref: str) -> list[tuple[str, str]]:
    diff = _git_diff(wt_path, base_ref, "--unified=0")
    if diff.returncode != 0:
        return []
    findings: list[tuple[str, str]] = []
    current = "<unknown>"
    for line in diff.stdout.splitlines():
        if line.startswith("+++ b/"):
            current = line[6:].strip()
            continue
        if not line.startswith("+") or line.startswith("+++"):
            continue
        added = line[1:]
        for rule, pattern in _SECRET_PATTERNS:
            if pattern.search(added):
                findings.append((current, rule))
    return findings


def run_quality_and_escalation_gates(
    cfg: Config,
    wt_path: Path,
    allow_flags: list[str],
    env: dict[str, str] | None = None,
) -> tuple[int, str]:
    """Run deterministic repository gates. 42 means human escalation, 10 means no changes."""
    gate_env = dict(os.environ if env is None else env)
    # Rename detection would hide the old path (e.g. `git mv .claimd.toml x`),
    # letting a PR silently delete the protected file from its protected path.
    changed = _git_diff(wt_path, cfg.base_ref, "--no-renames", "--name-only")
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

    script_paths = _custom_script_paths(cfg)
    script_protected = (
        [path for path in files if _matches_protected_path(path, script_paths)]
        if script_paths
        else []
    )
    ci_protected = [path for path in files if _matches_protected_path(path, cfg.ci_protected_paths)]
    config_protected = [path for path in files if _is_claimd_config_path(path)]
    if (ci_protected or script_protected or config_protected) and "allow:ci" not in allow_flags:
        # 仅 allow:docs / allow:large-diff 不可绕过；必须显式 allow:ci。
        protected_either = list(
            dict.fromkeys(ci_protected + script_protected + config_protected)
        )
        listing = "\n".join(f"- {path}" for path in protected_either)
        return 42, (
            "ESCALATION: CI/workflow, gate-script, or .claimd.toml paths changed. "
            "Add allow:ci to proceed.\n" + listing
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

    if "allow:large-diff" not in allow_flags:
        changed_lines = _changed_line_count(wt_path, cfg.base_ref)
        if changed_lines > cfg.max_changed_lines:
            return 42, (
                f"ESCALATION: changed line count ({changed_lines}) exceeds limit "
                f"({cfg.max_changed_lines}). Add allow:large-diff to proceed."
            )
        oversized = _oversized_files(wt_path, files, cfg.max_file_size_kb)
        if oversized:
            listing = "\n".join(f"- {path} ({size // 1024} KB)" for path, size in oversized)
            return 42, (
                f"ESCALATION: changed file size exceeds {cfg.max_file_size_kb} KB "
                "limit. Add allow:large-diff to proceed.\n" + listing
            )

    if cfg.secret_scan and "allow:secrets" not in allow_flags:
        findings = _scan_added_secrets(wt_path, cfg.base_ref)
        if findings:
            # 只列文件名 + 规则名，绝不回显命中的密钥。
            listing = "\n".join(f"- {path}: rule={rule}" for path, rule in findings)
            return 42, (
                "ESCALATION: possible secret material in added lines. "
                "Add allow:secrets to proceed.\n" + listing
            )

    for command in (cfg.custom_script, cfg.test_cmd, cfg.docs_cmd):
        if not command.strip():
            continue
        code, output = _run(command, wt_path, gate_env, cfg.gate_timeout_sec)
        if code != 0:
            return code, output
    return 0, f"All gates passed ({len(files)} changed files)."
