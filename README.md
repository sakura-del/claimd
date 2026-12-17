# claimd

**`claimd`** — Like OpenAI Symphony, but **GitHub-native**, **zero-dependency Python**, **human-in-the-loop by design**, and built to run 24/7 on a single Linux box via `systemd`.

**English** | [简体中文](./README.zh-CN.md)

[![PyPI version](https://img.shields.io/pypi/v/claimd)](https://pypi.org/project/claimd/)
[![CI](https://github.com/sakura-del/claimd/actions/workflows/ci.yml/badge.svg)](https://github.com/sakura-del/claimd/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue)
![Zero runtime dependencies](https://img.shields.io/badge/runtime%20dependencies-0-brightgreen)
![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)

| Dimension | `claimd` | `openai/symphony` | `claude-code-action` | DIY Cron + Worktree Scripts |
| :--- | :--- | :--- | :--- | :--- |
| **Tracker & Stack** | **GitHub Issues/PRs**, Pure Python 3.11+ (`0` deps) | Linear-first, Elixir / OTP | GitHub Actions Runner (TypeScript) | GitHub CLI + Bash / Python |
| **Idle Polling Cost** | **0 Tokens** (Deterministic L0 loop) | 0 Tokens (Orchestrator loop) | 0 Tokens (Webhook triggered) | Varies (Often burns tokens or cron-spams) |
| **Session Cache & Context** | **Persistent local worktree + `--resume`** | Isolated workspace per run | Cold-start container on every trigger | Stateless retry or context loss |
| **Human Co-Editing Safety** | **Assignee yield + Remote rebase sync + SHA-anchored push** | Agent-owned branch model | Manual conflict resolution | Blind `--force` overwrite or crash |
| **Escalation Guardrails** | **Hard diff/path gates (`exit 42`) → `allow:*` warm resume** | Prompt-level instructions | CI failure only | Infinite retry loop or hard abort |
| **Zombie / Split-Brain Defense** | **SQLite WAL lease + `PGID` tree kill + `epoch` fencing** | OTP supervisor tree | GitHub Actions timeout | `flock` only (prone to orphan processes) |
| **Merge Philosophy** | **Physical No-Auto-Merge** + Release-Please clean commits | Autonomous land / merge | Can auto-commit / merge if permitted | Often unsafe auto-merge |

These are architecture trade-offs, not benchmarks or claims about correctness for every workflow.

## Why claimd?

A coding agent should not burn tokens while idle, overwrite a developer's commit, retry forever, or merge its own work. `claimd` keeps orchestration deterministic: Python, SQLite, `git`, `gh`, and a headless coding CLI do the work; the model is invoked only when there is a concrete issue or actionable PR feedback.

- **0-token L0 polling:** lease recovery, CI/review aggregation, label transitions, and cleanup are ordinary code.
- **Human-safe by construction:** assignees yield the worktree; remote human commits are rebased before resume; unexpected SHAs are never overwritten.
- **Physical no-auto-merge boundary:** workers do not receive merge tooling. Green CI produces a human-review notification, not a merge.
- **Release-Please native history:** one root-cause `fix:` commit per branch; automated follow-ups use `chore(claimd): ...`.
- **Small-server friendly:** standard-library Python, local SQLite, per-repository `systemd --user` services, and bounded worker slots.

## Architecture & state machine

```mermaid
stateDiagram-v2
    [*] --> Open: status:claim-ready
    Open --> Claimed: atomic SQLite claim / epoch++
    Claimed --> Warned: 90m soft lease expired
    Warned --> Claimed: worker makes progress
    Warned --> Claimed: 30m grace expired / kill old PGID / epoch++
    Claimed --> NeedsDecision: hard gate 42 or conflict
    Claimed --> Open: transient failure below circuit breaker
    Claimed --> Failed: repeated worker failures
    NeedsDecision --> Claimed: human reply + allow labels + resume
    Claimed --> PROpened: gates green + safe push + Draft PR
    PROpened --> Claimed: failed CI or actionable review / warm resume
    PROpened --> NeedsDecision: review circuit breaker or human assignee
    PROpened --> Closed: PR merged or closed
    Failed --> Open: explicit human requeue
    Closed --> [*]
```

Every worker receives an isolated git worktree, an epoch, and a worker slot. The slot exports `CLAIMD_WORKER_SLOT`, `CLAIMD_PORT_OFFSET`, and optional slot-expanded `DATABASE_URL` / `TEST_DATABASE_URL` values. POSIX systems use process-group termination; Windows tests and fallback paths use the worker PID.

## 3-minute quickstart

### Install with your AI Agent (1 prompt)

Paste this one sentence into Claude Code, Cursor, Codex, or OpenCode:

```text
Read https://raw.githubusercontent.com/sakura-del/claimd/main/skills/setup-claimd/SKILL.md and follow it to install and configure claimd in this repository. Do not enable any long-running service or write secrets until I explicitly approve.
```

The same skill is versioned in this repository at [`skills/setup-claimd/SKILL.md`](./skills/setup-claimd/SKILL.md) — install or symlink it into your agent's skills directory to reuse it offline. It checks prerequisites, installs `claimd`, initializes the repository idempotently, detects the tech stack, asks only two preference questions, and verifies with `claimd doctor` + `claimd run --dry-run` before anything starts.

### Install

After the package is published to PyPI:

```bash
uv tool install claimd
# or
pipx install claimd
```

From a source checkout:

```bash
python -m pip install -e .
```

Host prerequisites are Python 3.11+, `git`, an authenticated GitHub CLI (`gh auth login`), and one coding-agent CLI on PATH: `claude` (default), `codex`, or `agy` (Google Antigravity CLI; the retired `gemini` provider name resolves to it). No Python runtime package is downloaded by `claimd` itself.

### Initialize a repository

Copy the closest example from [`examples/`](./examples/) to `.claimd.toml`, or generate the commented default:

```bash
cd /path/to/your/repository
claimd init --init-labels
claimd doctor
claimd run --dry-run
claimd status
```

`claimd init` never overwrites an existing config. It idempotently adds `.claimd/`, `.claimd-handoff.md`, and `.claimd-feedback.md` to `.gitignore`. Add `--with-claude-md` to create the agent safety protocol; without that flag, an existing `CLAUDE.md` is updated but a missing one is left alone.

Add `--with-templates` to drop in community-facing GitHub issue forms, a PR template, and CODEOWNERS. Bug and feature forms start at `status:triage` — automation never claims an untriaged report, so prompt-injection text in a public issue cannot reach the agent before a maintainer promotes it:

```bash
claimd init --with-templates   # writes .github/ISSUE_TEMPLATE/*, PULL_REQUEST_TEMPLATE.md, CODEOWNERS
```

Example status output:

```text
ISSUE | STATUS         | EPOCH | SLOT | PID/ALIVE | PR   | ROUNDS | LEASE_LEFT | BRANCH
42    | PR_OPENED      | 1     | 0    | -/False   | 51   | 0      | -          | agent/issue-42

Active workers: 0/2 slots; closed tasks: 3
```

Label an issue `status:claim-ready` to enqueue it. A Draft PR is the normal terminal output; a human always decides whether to merge.

## Plan mode (`mode:plan`)

Add `mode:plan` alongside `status:claim-ready` when you want a design proposal before code edits. The worker runs a read-only pass (`Edit`/`Write` and repo gate commands are not granted), posts the implementation plan as an issue comment, and parks the task in `status:needs-decision` without committing or pushing. To approve, remove **both** `mode:plan` and `status:needs-decision`; the same Claude session resumes (`--resume`) in implementation mode. Removing only one label keeps the task parked.

## Dual-machine production guide

Use your laptop for development and a remote Linux host for the deterministic daemon. Both can safely work on the same issue branch.

1. On the server, install `claimd`, authenticate `gh`, and configure Claude Code. Keep API tokens in the server's environment or Claude configuration, never in `.claimd.toml`.
2. Run `claimd init`, then `claimd doctor` and `claimd run --dry-run` in the target clone.
3. Generate an independent user service for each repository:

   ```bash
   claimd install-systemd
   systemctl --user daemon-reload
   systemctl --user enable --now claimd-your-repository.service
   loginctl enable-linger "$USER"
   journalctl --user -u claimd-your-repository.service -f
   ```

4. Put `CLAIMD_DB_URL_TEMPLATE` and other secrets in `~/.config/claimd/<slug>.env` (mode `600`). A template such as `.../test_db_{slot}` receives the allocated worker slot.
5. Use `claimd status` to inspect leases, live workers, slots, PRs, and branches without opening the database.

### Human-Agent Co-Editing Without Overwrites

- **Assignee territory:** with `bot_login = ""`, any assignee makes the issue human-owned. If an assignee appears during execution, `claimd` stops the worker and preserves the worktree as `NeedsDecision`. Set `bot_login` to exempt only your dedicated automation account.
- **Remote edits:** before `resume_pr` or `resume_decision`, `claimd` fetches the exact issue branch, rebases non-conflicting human commits, injects `git log --stat` into the prompt, and aborts the rebase on conflict.
- **SHA-anchored push:** normal fast-forward push is attempted first. Only a new-epoch takeover can use `--force-with-lease=refs/heads/<branch>:<expected_sha>`, so an unexpected remote commit is never overwritten.
- **No prompt injection:** an issue comment only counts as a human decision when `authorAssociation` is `OWNER`, `MEMBER`, or `COLLABORATOR`, when the author is listed in `trusted_users`, or when it comes from a configured review bot. Strangers' comments and outsider review threads are ignored entirely.

### Deterministic Hard Gates + Warm `--resume`

The built-in gate checks the diff against `origin/<base_branch>...HEAD`, file count, protected paths, CI-workflow paths, optional Nix hashes, a custom script, tests, and docs checks. Exit `42` suspends the worktree for a human decision; ordinary test failures trigger bounded local retries in the same Claude session. Adding `allow:*` and removing `status:needs-decision` resumes with prior context instead of starting cold.

`.github/` is protected independently: `allow:docs` does not cover it, only `allow:ci` does, so workflow and action changes always require an explicit human exemption.

### 90m Soft Lease + PGID Tree Kill + Epoch Fencing

A claimed issue gets a soft lease and grace period. Before takeover, `claimd` terminates the old worker tree and increments the epoch. Every GitHub write checks the epoch, preventing a stale worker from pushing or commenting after another worker owns the issue.

### Physical No-Auto-Merge & Release-Please Native

The agent is not given `git push`, `gh pr create`, or `gh pr merge`; the outer worker performs only the first two after gates and epoch checks. Merge remains human-only. Commit subjects are normalized so Release Please sees one `fix:` for the root fix and `chore(claimd):` for subsequent automatic work.

## Docker Compose

For a self-contained daemon host, use the published image:

```bash
cp examples/docker.env.example .env   # set CLAIMD_GITHUB_REPO, GH_TOKEN, model credentials
docker compose up -d
docker compose logs -f claimd
```

The compose file uses **named volumes** for the clone, worktrees, and the agent home. Never bind-mount a host checkout into `/data/repo-base`: worktree metadata stores absolute paths and sharing it corrupts the host repository. To add a toolchain (Go, Rust, ...), overlay the image:

```dockerfile
FROM ghcr.io/sakura-del/claimd:latest
USER root
RUN apt-get update && apt-get install -y --no-install-recommends golang-go && rm -rf /var/lib/apt/lists/*
USER claimd
```

For a **public** repository, run claimd in Docker and use a fine-grained PAT scoped to that single repository with only `Contents`, `Issues`, and `Pull requests` read-write access. The compose service drops all Linux capabilities (`cap_drop: ALL`), blocks privilege escalation (`no-new-privileges:true`), caps PIDs, and keeps the clone and worktrees in named volumes, so a prompt-injected command cannot reach the host.

Tags `v*` publish `ghcr.io/sakura-del/claimd:latest`, `:<tag>`, and `:<major.minor>` via the `docker.yml` workflow; every pull request builds the image and runs a container smoke test (uid 1000, `claimd`, `git`, `gh`, `claude`, and `tini` all working).

## Configuration

`.claimd.toml` uses `[repo]`, `[daemon]`, `[claude]`, `[runner]`, `[triage]`, `[gates]`, `[paths]`, and `[isolation]`. Every documented scalar can be overridden with a `CLAIMD_*` environment variable (for example `CLAIMD_BASE_BRANCH`, `CLAIMD_MAX_WORKERS`, `CLAIMD_TEST_CMD`, and `CLAIMD_DB_URL_TEMPLATE`). Collaboration keys include `bot_login`, `auto_assign_bot`, `maintainers`, `trusted_users`, and `ci_protected_paths`. Cost guards live in `[daemon]`: `max_cost_per_issue_usd` and `max_daily_cost_usd` (0 = unlimited); `claimd status` shows each task's `total_cost_usd` / `total_turns` plus the daemon's 24h `daily_cost_usd`. Optional rotating daemon file logging also lives in `[daemon]` (`log_file`, `log_max_bytes`, `log_backup_count`); inspect daemon or per-issue worker logs with `claimd logs [--issue N] [--tail 100] [--follow]`. See the commented generated file and [`examples/`](./examples/).

## Multi-repo orchestration

One daemon can supervise several repositories while keeping their worktrees, SQLite state, and labels isolated. Declare them in `~/.config/claimd/repos.toml` (or pass `--manifest`; `CLAIMD_MULTI_CONFIG` and `CLAIMD_MAX_TOTAL_WORKERS` also work):

```toml
max_total_workers = 4   # global cap across every repository
poll_interval_sec = 60

[[repos]]
path = "/home/ylin/dev/repo-a"

[[repos]]
path = "/home/ylin/dev/repo-b"
```

```bash
claimd daemon --multi          # one process, one global worker budget
claimd status --all            # per-repo tables + totals
claimd status --all --json     # {"manifest", "max_total_workers", "repos": [...], "totals": {...}}
claimd ui --all                # zero-dependency read-only live dashboard on http://127.0.0.1:8787
```

For a single repository, run `claimd ui` (pass `--host`, `--port`, `--open`, or `--manifest` as needed). On remote servers, keep the default loopback bind (`127.0.0.1:8787`) and forward locally via `ssh -L 8787:127.0.0.1:8787 <host>`. The dashboard is strictly read-only, works offline, and streams per-repo daemon logs and per-issue worker logs over SSE alongside live task phases.

Each repository still uses its own `.claimd.toml`, `state.db`, and worktree root; `max_workers` stays the per-repo cap while `max_total_workers` bounds the total spawned by the supervisor. A tick that fails in one repository is logged and never stops the others. Existing single-repo commands (`claimd daemon`, `claimd status`) are unchanged.

## Guardrails & escalation protocol

| Label | Meaning |
| --- | --- |
| `status:claim-ready` | Available for atomic claiming; mutually exclusive with `needs_proposal` |
| `status:claimed` / `status:warned` | Active lease / soft-lease warning |
| `status:pr-opened` | Draft PR exists; daemon watches CI and reviews |
| `status:needs-decision` | Worktree preserved for a human decision |
| `status:failed` | Failure circuit breaker stopped automatic retries |
| `allow:large-diff` | Exceed `gates.max_changed_files` intentionally |
| `allow:docs` | Permit configured protected paths |
| `allow:ci` | Permit `.github/` workflow or action changes (`allow:docs` does **not** cover them) |
| `allow:nix` | Permit a Nix change without a hash update when `nix_hash_check` is enabled |
| `mode:plan` | Read-only planning pass; approving requires removing it together with `status:needs-decision` |
| `ci-broken` | Deterministic base-branch CI incident fingerprint |

To resume a suspended issue, reply with the decision, add the required `allow:*` labels, and remove `status:needs-decision`. No automatic transition merges a PR.

## Runner adapters

[`src/claimd/runners.py`](./src/claimd/runners.py) ships a standard-library registry with three built-in backends — Claude Code (`claude`, default), OpenAI Codex CLI (`codex`), and Google Antigravity CLI (`agy`; the legacy `gemini` provider name resolves to it) — behind one interface:

```python
invoke(worktree, prompt, resume_session, env) -> RunnerResult(
    session_id, summary, cost_usd, num_turns, provider
)
```

Select the backend with `[runner].provider`; `model`, `timeout_sec`, `max_turns`, and `extra_args` override the legacy `[claude]` values (empty / `0` falls back). Read-only passes (`mode:plan` and `[triage]`) use each CLI's own read-only mode: Claude gets `READ_ONLY_TOOLS` only, Codex runs `--sandbox read-only`, Antigravity runs `--mode plan`. Worker sessions get write access (`workspace-write` / `--dangerously-skip-permissions`).

Sessions are scoped per backend: `issue_tasks` persists `(session_provider, session_id)`, and on a backend switch claimd never forwards the old CLI's session id — it drops native resume once and continues from `.claimd-handoff.md`. This prevents silent cross-CLI session confusion. Additional adapters can call `register_runner(name, cls)`; `create_runner(..., provider_override=...)` also lets `[triage].provider` cross-review with a different backend than the worker.

## PyPI Trusted Publishing

Tags matching `v*` run tests, build sdist/wheel, and publish through PyPI OIDC with no stored API token. Before the first tag, configure the repository, `.github/workflows/publish.yml` workflow, environment (if used), and project name in PyPI's Trusted Publishing settings. The workflow grants only `id-token: write` and `contents: read`.

## Development

```bash
python -m unittest discover -s tests -v
python -m pip install -e .
claimd --help
```

Tests use temporary local Git repositories; no network, real GitHub repository, model invocation, or third-party Python test dependency is required. CI runs Python 3.11–3.13 on Ubuntu and Windows.

## License

MIT — see [LICENSE](./LICENSE).
