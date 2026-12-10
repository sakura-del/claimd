from __future__ import annotations

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import __version__
from .config import Config, load_config
from .db import TaskStore, is_pgid_alive
from .gh_client import ensure_labels


CONFIG_TEMPLATE = '''# claimd v0.1.0 — safe defaults; all values can use CLAIMD_* environment overrides.
[repo]
base_branch = "main"
branch_prefix = "agent/issue-"
bot_login = ""  # Empty: every assignee is treated as a human territory owner.
review_bots = ["coderabbitai"]
auto_claim_ci_issues = false
max_open_ci_issues = 3
mark_pr_ready_on_green = false

[daemon]
poll_interval_sec = 60
max_workers = 2
lease_duration_sec = 5400
grace_duration_sec = 1800
pr_debounce_sec = 240
log_retention_days = 14

[claude]
timeout_sec = 5100
max_turns = 45
model = ""
strict_mcp = true
mcp_config = ""

[runner]
provider = "claude"  # Extension point: codex / opencode / custom.

[gates]
max_changed_files = 8
protected_paths = ["docs/", "contracts/"]
nix_hash_check = false
test_cmd = ""  # Example: "pytest -q" or "go test -race ./..."
docs_cmd = ""
custom_script = ""
max_local_retries = 2

[isolation]
port_base = 21000
worktree_init_cmd = ""
# Put CLAIMD_DB_URL_TEMPLATE in ~/.config/claimd/<repo>.env, not in Git.
'''

CLAUDE_RULES = '''

## Autonomous Repair Rules (claimd)

- Work only inside the assigned git worktree and make the smallest root-cause change.
- Never push, create/merge a PR, or edit GitHub directly; the outer worker owns those operations.
- Never run an unbounded/full test suite when a targeted deterministic gate is available.
- Put `NEEDS_DECISION: <reason>` on the first line when protected paths, dependency policy,
  or product intent requires human approval. Put `RELEASED: <reason>` on the first line to
  abandon safely. Normal responses briefly state the root cause and verification evidence.
- Preserve unrelated user changes. Use Conventional Commits; claimd creates the single
  `fix:` commit and uses `chore(claimd): ...` for subsequent automated checkpoints.
'''


def _run(cmd: list[str], cwd: Path | None = None, timeout: int = 20) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=cwd,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _append_missing(path: Path, lines: list[str]) -> bool:
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    missing = [line for line in lines if line not in existing.splitlines()]
    if not missing:
        return False
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        if existing and not existing.endswith("\n"):
            handle.write("\n")
        handle.write("\n".join(missing) + "\n")
    return True


def command_init(args: argparse.Namespace) -> int:
    cfg = load_config(args.repo)
    cfg.repo_root.mkdir(parents=True, exist_ok=True)
    config_path = cfg.repo_root / ".claimd.toml"
    if config_path.exists():
        print(f"[SKIP] {config_path} already exists")
    else:
        config_path.write_text(CONFIG_TEMPLATE, encoding="utf-8", newline="\n")
        print(f"[OK] created {config_path}")

    changed = _append_missing(
        cfg.repo_root / ".gitignore",
        [".claimd/", ".claimd-handoff.md", ".claimd-feedback.md"],
    )
    print(f"[{'OK' if changed else 'SKIP'}] .gitignore runtime exclusions")

    claude_path = cfg.repo_root / "CLAUDE.md"
    if claude_path.exists() or args.with_claude_md:
        existing = claude_path.read_text(encoding="utf-8") if claude_path.exists() else ""
        if "Autonomous Repair Rules (claimd)" in existing:
            print("[SKIP] CLAUDE.md claimd rules")
        else:
            with claude_path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(CLAUDE_RULES)
            print("[OK] appended CLAUDE.md claimd rules")
    else:
        print("[SKIP] CLAUDE.md absent (use --with-claude-md to create it)")

    if args.init_labels:
        ensure_labels(cfg.repo_root)
        print("[OK] GitHub status/allow/ci-broken labels initialized")
    print(f"Next: claimd -C {cfg.repo_root} doctor")
    return 0


def _check(results: list[tuple[str, str, str]], level: str, name: str, detail: str) -> None:
    results.append((level, name, detail))
    print(f"[{level}] {name}: {detail}")


def command_doctor(args: argparse.Namespace) -> int:
    results: list[tuple[str, str, str]] = []
    _check(
        results,
        "OK" if sys.version_info >= (3, 11) else "FAIL",
        "Python",
        sys.version.split()[0],
    )
    for executable in ("git", "gh", "claude"):
        path = shutil.which(executable)
        _check(results, "OK" if path else "FAIL", executable, path or "not found on PATH")

    if shutil.which("gh"):
        auth = _run(["gh", "auth", "status"])
        _check(results, "OK" if auth.returncode == 0 else "FAIL", "gh auth", (auth.stderr or auth.stdout).strip().splitlines()[-1] if (auth.stderr or auth.stdout).strip() else "unknown")
    if shutil.which("claude"):
        version = _run(["claude", "--version"])
        _check(results, "OK" if version.returncode == 0 else "FAIL", "Claude Code", (version.stdout or version.stderr).strip())

    try:
        cfg = load_config(args.repo)
        _check(results, "OK", "config", f"{cfg.repo_root / '.claimd.toml'} (base={cfg.base_branch}, runner={cfg.runner_provider})")
    except Exception as exc:
        _check(results, "FAIL", "config", str(exc))
        cfg = None

    repo = cfg.repo_root if cfg else Path(args.repo).resolve()
    for key in ("user.name", "user.email"):
        value = _run(["git", "config", "--get", key], cwd=repo)
        _check(results, "OK" if value.returncode == 0 and value.stdout.strip() else "FAIL", f"git {key}", value.stdout.strip() or "missing")

    if sys.platform.startswith("linux") and shutil.which("loginctl"):
        user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
        linger = _run(["loginctl", "show-user", user, "-p", "Linger"])
        detail = linger.stdout.strip() or linger.stderr.strip()
        _check(results, "OK" if detail == "Linger=yes" else "WARN", "systemd Linger", detail or "unknown")

    return 1 if any(level == "FAIL" for level, _, _ in results) else 0


def _lease_text(value: int | None) -> str:
    if not value:
        return "-"
    remaining = max(0, int(value) - int(time.time()))
    return f"{remaining // 60}m" if remaining else "expired"


def command_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.repo)
    if not cfg.db_path.exists():
        print(f"No claimd tasks yet ({cfg.db_path} does not exist).")
        return 0
    store = TaskStore(cfg.db_path)
    rows = store.conn.execute("SELECT * FROM issue_tasks ORDER BY updated_at DESC").fetchall()
    if not rows:
        print("No claimd tasks yet.")
        return 0
    print("ISSUE | STATUS         | EPOCH | SLOT | PID/ALIVE | PR   | ROUNDS | LEASE_LEFT | BRANCH")
    print("------+----------------+-------+------+-----------+------+--------+------------+-------")
    active = 0
    closed = 0
    for row in rows:
        pid = row["worker_pgid"]
        alive = is_pgid_alive(pid)
        active += int(alive)
        closed += int(row["status"] == "CLOSED")
        print(
            f"{row['issue_number']:<5} | {row['status']:<14} | {row['epoch']:<5} | "
            f"{row['worker_slot'] or 0:<4} | {str(pid or '-'):>5}/{str(alive):<5} | "
            f"{str(row['pr_number'] or '-'):<4} | {row['fix_rounds']:<6} | "
            f"{_lease_text(row['lease_until']):<10} | {row['branch_name']}"
        )
    print(f"\nActive workers: {active}/{cfg.max_concurrent_workers} slots; closed tasks: {closed}")
    return 0


def command_run(args: argparse.Namespace) -> int:
    from .daemon import run_tick

    cfg = load_config(args.repo)
    cfg.ensure_dirs()
    store = TaskStore(cfg.db_path)
    run_tick(cfg, store, dry_run=args.dry_run)
    return 0


def command_daemon(args: argparse.Namespace) -> int:
    from .daemon import log, run_tick

    cfg = load_config(args.repo)
    cfg.ensure_dirs()
    store = TaskStore(cfg.db_path)
    stopped = threading.Event()

    def request_stop(signum: int, _frame: object) -> None:
        log.info("Received signal %s; stopping after the current tick", signum)
        stopped.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, request_stop)
    log.info("claimd daemon started (repo=%s, poll=%ss)", cfg.repo_root, cfg.poll_interval_sec)
    while not stopped.is_set():
        try:
            run_tick(cfg, store)
        except Exception as exc:
            log.exception("Tick failed; retrying next cycle: %s", exc)
        stopped.wait(cfg.poll_interval_sec)
    return 0


def _systemd_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def command_install_systemd(args: argparse.Namespace) -> int:
    if not sys.platform.startswith("linux"):
        print("[FAIL] install-systemd is supported only on Linux", file=sys.stderr)
        return 1
    cfg = load_config(args.repo)
    slug = args.name or cfg.repo_root.name
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", slug):
        print("[FAIL] --name must contain only letters, digits, dot, underscore, or dash", file=sys.stderr)
        return 2
    config_dir = Path.home() / ".config" / "claimd"
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    config_dir.mkdir(parents=True, exist_ok=True)
    unit_dir.mkdir(parents=True, exist_ok=True)
    env_path = config_dir / f"{slug}.env"
    if not env_path.exists():
        env_path.write_text(
            f"CLAIMD_REPO_ROOT={_systemd_quote(str(cfg.repo_root))}\n"
            "# CLAIMD_DB_URL_TEMPLATE=\"postgresql://user:password@host/db_{slot}\"\n",
            encoding="utf-8",
            newline="\n",
        )
        env_path.chmod(0o600)
    else:
        env_path.chmod(0o600)
        print(f"[SKIP] {env_path} already exists")

    executable = shutil.which("claimd")
    command = (
        _systemd_quote(executable)
        if executable
        else f"{_systemd_quote(sys.executable)} -m claimd.cli"
    )
    unit_path = unit_dir / f"claimd-{slug}.service"
    unit_path.write_text(
        f"""[Unit]
Description=claimd deterministic Issue-to-PR daemon ({slug})
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory={_systemd_quote(str(cfg.repo_root))}
EnvironmentFile={env_path}
Environment=PYTHONUNBUFFERED=1
ExecStart={command} -C {_systemd_quote(str(cfg.repo_root))} daemon
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
""",
        encoding="utf-8",
        newline="\n",
    )
    print(f"[OK] wrote {unit_path}")
    print(f"[OK] environment: {env_path} (mode 600)")
    print("Next:")
    print("  systemctl --user daemon-reload")
    print(f"  systemctl --user enable --now claimd-{slug}.service")
    print(f"  journalctl --user -u claimd-{slug}.service -f")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="claimd", description="Deterministic, human-safe GitHub Issue-to-PR daemon")
    parser.add_argument("--version", action="version", version=f"claimd {__version__}")
    parser.add_argument("-C", "--repo", default=".", help="target repository path (default: current directory)")
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="initialize a target repository")
    init.add_argument("--init-labels", action="store_true")
    init.add_argument("--with-claude-md", action="store_true")
    init.set_defaults(handler=command_init)

    doctor = sub.add_parser("doctor", help="check local and repository prerequisites")
    doctor.set_defaults(handler=command_doctor)

    status = sub.add_parser("status", help="show SQLite task and lease status")
    status.set_defaults(handler=command_status)

    run = sub.add_parser("run", help="run one deterministic polling tick")
    run.add_argument("--dry-run", action="store_true")
    run.set_defaults(handler=command_run)

    daemon = sub.add_parser("daemon", help="run the 24/7 polling loop")
    daemon.set_defaults(handler=command_daemon)

    install = sub.add_parser("install-systemd", help="install a per-repository user service")
    install.add_argument("--name", help="service slug (default: repository directory name)")
    install.set_defaults(handler=command_install_systemd)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    # run/daemon construct Config internally; propagate -C to that boundary.
    os.environ["CLAIMD_REPO_ROOT"] = str(args.repo)
    return int(args.handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
