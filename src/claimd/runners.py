from __future__ import annotations

import json
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .config import Config


@dataclass
class RunnerResult:
    session_id: str | None
    summary: str
    cost_usd: float = 0.0
    num_turns: int = 0


def _as_float(value: object) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _as_int(value: object) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


class AgentRunner(Protocol):
    def invoke(
        self,
        worktree: Path,
        prompt: str,
        resume_session: str | None,
        env: dict[str, str],
    ) -> RunnerResult:
        """Run one headless repair session and return its resumable id and summary."""


ALLOWED_TOOLS = (
    "Read", "Edit", "Write", "Glob", "Grep",
    "Bash(git status:*)", "Bash(git diff:*)", "Bash(git log:*)", "Bash(git show:*)",
    "Bash(pytest:*)", "Bash(python -m pytest:*)", "Bash(python3 -m pytest:*)",
    "Bash(go test:*)", "Bash(ruff check:*)", "Bash(black --check:*)", "Bash(mypy:*)",
    "Bash(alembic:*)", "Bash(uv run:*)", "Bash(make docscheck:*)",
    "Bash(npm run:*)", "Bash(pnpm run:*)", "Bash(pnpm test:*)", "Bash(pnpm typecheck:*)",
    "Bash(npx vitest run:*)",
)
# `mode:plan` 只读规划：只允许读文件与只读 git 查看；没有 Edit/Write，
# 也不保留 `uv run` / `npm run` / `pytest` / `alembic` 这类能执行仓库代码、
# 间接写盘或改状态的 shell 入口。
READ_ONLY_TOOLS = (
    "Read", "Glob", "Grep",
    "Bash(git status:*)", "Bash(git diff:*)", "Bash(git log:*)", "Bash(git show:*)",
)
TRANSIENT_FAILURE_MARKERS = (
    "econnreset", "connection dropped", "connection error", "socket hang up",
    "etimedout", "econnrefused", "epipe", "ssl_error", "ssl error", "fetch failed",
    "api error: 5", "overloaded",
)


class ClaudeRunner:
    def __init__(
        self,
        cfg: Config,
        read_only: bool = False,
        model_override: str = "",
        max_turns_override: int | None = None,
    ):
        self.cfg = cfg
        self.read_only = read_only
        self.model_override = (model_override or "").strip()
        self.max_turns_override = max_turns_override

    def invoke(
        self,
        worktree: Path,
        prompt: str,
        resume_session: str | None,
        env: dict[str, str],
    ) -> RunnerResult:
        attempts = max(0, self.cfg.claude_invoke_retries) + 1
        for attempt in range(1, attempts + 1):
            try:
                return self._invoke_once(worktree, prompt, resume_session, env)
            except RuntimeError as exc:
                transient = any(marker in str(exc).lower() for marker in TRANSIENT_FAILURE_MARKERS)
                if attempt >= attempts or not transient:
                    raise
                delay = max(1, self.cfg.claude_retry_backoff_sec) * attempt
                print(f"[claimd] transient runner failure; retrying in {delay}s: {exc}"[:600], file=sys.stderr)
                time.sleep(delay)
        raise RuntimeError("runner retries exhausted")  # pragma: no cover

    def _invoke_once(
        self, worktree: Path, prompt: str, resume_session: str | None, env: dict[str, str]
    ) -> RunnerResult:
        result = subprocess.run(
            self._build_command(prompt, resume_session),
            cwd=worktree,
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=self.cfg.claude_timeout_sec,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        if result.returncode != 0 and resume_session:
            handoff = worktree / ".claimd-handoff.md"
            context = handoff.read_text(encoding="utf-8") if handoff.exists() else ""
            fallback = f"Previous session handoff:\n{context}\n\nCurrent task:\n{prompt}"
            return self._invoke_once(worktree, fallback, None, env)
        if result.returncode != 0:
            detail = "\n".join(
                part.strip() for part in (result.stderr, result.stdout) if part and part.strip()
            )
            raise RuntimeError(f"claude exited {result.returncode}: {detail[-4000:]}")
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                "claude returned non-JSON output "
                f"(exit={result.returncode}): stdout={result.stdout[-1000:]!r} "
                f"stderr={result.stderr[-1000:]!r}"
            ) from exc
        return RunnerResult(
            payload.get("session_id"),
            payload.get("result", "").strip(),
            _as_float(payload.get("total_cost_usd")),
            _as_int(payload.get("num_turns")),
        )

    def _build_command(self, prompt: str, resume_session: str | None) -> list[str]:
        cfg = self.cfg
        model = self.model_override or cfg.claude_model
        max_turns = (
            self.max_turns_override
            if self.max_turns_override is not None
            else cfg.claude_max_turns
        )
        cmd = [
            "claude", "-p", prompt, "--output-format", "json",
            "--max-turns", str(max_turns),
        ]
        if cfg.claude_strict_mcp:
            cmd.append("--strict-mcp-config")
        if cfg.claude_mcp_config:
            cmd.extend(["--mcp-config", cfg.claude_mcp_config])
        tools = READ_ONLY_TOOLS if self.read_only else ALLOWED_TOOLS
        for tool in tools:
            cmd.extend(["--allowedTools", tool])
        # Permit the repository's exact deterministic checks without allowing git push/PR writes.
        if not self.read_only:
            for gate_command in (cfg.test_cmd, cfg.docs_cmd, cfg.custom_script):
                if gate_command.strip():
                    cmd.extend(["--allowedTools", f"Bash({gate_command.strip()}:*)"])
        if model:
            cmd.extend(["--model", model])
        if resume_session:
            cmd.extend(["--resume", resume_session])
        return cmd


def create_runner(
    cfg: Config,
    read_only: bool = False,
    model_override: str = "",
    max_turns_override: int | None = None,
) -> AgentRunner:
    if cfg.runner_provider == "claude":
        return ClaudeRunner(
            cfg,
            read_only=read_only,
            model_override=model_override,
            max_turns_override=max_turns_override,
        )
    raise ValueError(
        f"Unsupported runner provider {cfg.runner_provider!r}; "
        "claimd ships Claude Code, with codex/opencode/custom reserved for adapters"
    )
