---
name: setup-claimd
description: Install and configure claimd in a repository with zero risky side effects. Use when the user asks to set up claimd, enable autonomous GitHub issue fixing, configure claimd's daemon, or deploy claimd with systemd or Docker Compose.
---

# Setup claimd

Follow the steps in order. When a step needs the user (missing tool, repository choice,
service start, secrets), stop and wait for their answer.

**Non-negotiable rules**

- Never ask for, echo, or store plaintext tokens or passwords. GitHub credentials stay in
  `gh auth`; Anthropic/OpenAI credentials stay in the environment or the agent's own config.
- Never write secrets into `.claimd.toml`, `.claimd/`, unit files, or git.
- Never enable a long-running service, create labels, assign issues, or open PRs without the
  user's explicit approval at step 6.
- `claimd` never merges PRs and never pushes to the base branch. Keep it that way.

## 1. Environment preflight

Run and record:

```bash
python3 --version        # requires 3.11+
git --version
gh auth status           # requires an authenticated account with repo scope
claude --version         # requires Claude Code installed and usable
uname -s                 # Linux: systemd option; macOS/Windows: Docker or foreground
```

If something is missing, give the exact command and wait for the user:

- `gh auth login` (browser/device flow) for missing GitHub auth.
- `npm install -g @anthropic-ai/claude-code` (Node.js 22+) for missing Claude Code.
- `uv` (`https://docs.astral.sh/uv/`) or `pipx` for the recommended installers.

Do not print or request credentials to fix these; the user completes them in their own
terminal.

## 2. Install `claimd`

Prefer isolated tool installers, in this order:

```bash
uv tool install claimd          # preferred
pipx install claimd             # fallback
python -m pip install --user claimd   # last resort
```

Verify with `claimd --version`. Only use `python -m pip install -e .` when the user is
working from a source checkout.

## 3. Idempotent repository init

From the repository root:

```bash
claimd init --init-labels --with-claude-md --with-templates
```

- `init` never overwrites an existing `.claimd.toml`.
- `--init-labels` creates the `status:*` labels via `gh` (needs `repo` scope).
- `--with-claude-md` adds the agent safety protocol to `CLAUDE.md`.
- `--with-templates` adds `.github/ISSUE_TEMPLATE/*`, `PULL_REQUEST_TEMPLATE.md`, and
  `CODEOWNERS`. Bug/feature forms start at `status:triage`, so nothing is claimed until a
  maintainer promotes it to `status:claim-ready`.

## 4. Detect the stack and configure `.claimd.toml`

Read whichever of these exist: `pyproject.toml`, `go.mod`, `package.json`, `Cargo.toml`,
`Makefile`, `.github/workflows/*.yml`, and any `scripts/*gate*.sh`. Determine:

- `base_branch` — the repository default branch (`main` unless the project says otherwise).
- `test_cmd` — a fast deterministic gate (target under ~15 s), e.g.
  - Python: `python -m pytest -q tests`
  - Node: `npm test --silent`
  - Go: `go test ./...`
  - Rust: `cargo test --quiet`
  - Makefile: `make test`
  - If the repo already ships a fast gate script, prefer that.
- `docs_cmd` — OpenAPI export / docs build / `true` when the project has neither.

Edit only empty/unset fields in `.claimd.toml`; never overwrite values the user set. Keep the
diff minimal and show it to the user.

Then ask exactly two preference questions and wait:

1. **Maintainers and bot identity.** Who should be notified for review (`maintainers`)? For
   public repositories, should a separate machine user be used as `bot_login`? Explain the
   tradeoff: a personal account cannot approve/review its own PRs and its comments notify
   nobody, so an independent machine user is strongly recommended when `auto_assign_bot` or
   PR review requests are enabled. Never use the maintainer's personal account as the bot.
2. **Deployment.** `systemd` (Linux with a long-running host) or `Docker Compose` (portable,
   one-command restart)?

## 5. Zero-side-effect acceptance

```bash
claimd doctor
claimd run --dry-run
```

Report the full output, then summarize every `[WARN]`/`[FAIL]` with its consequence and the
remediation. Do not call the setup complete while a `[FAIL]` remains. `Bot identity` is a
WARN by design when no separate machine user is configured.

## 6. Start only after explicit approval

- **systemd** — generate the unit and environment file with `claimd install-systemd` (inspect
  its `--help` for the current flags), show the user the unit, `CLAIMD_REPO_ROOT`, log path,
  and whether `loginctl enable-linger` is needed, then ask *"May I enable and start the
  service?"* before running the enable/start command.
- **Docker Compose** — use `docker-compose.yml` plus `docker/claimd.env`. Confirm the three
  named volumes and how `gh`/Claude credentials enter the container. Never bind-mount the
  user's working repository into the agent container.

Only after an explicit "yes" start the service, then verify:

```bash
claimd status
```

Report: installed version, config path, base branch, gate command, bot identity decision,
deployment method, and any remaining manual step (for example, yanking a buggy release).
