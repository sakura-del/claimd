from __future__ import annotations

import json
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, Type

from .config import Config


@dataclass
class RunnerResult:
    session_id: str | None
    summary: str
    cost_usd: float = 0.0
    num_turns: int = 0
    provider: str = ""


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


def _json_events(stdout: str) -> list[dict[str, object]]:
    """Parse JSONL events, tolerating a single JSON object/array as well."""
    text = (stdout or "").strip()
    if not text:
        return []
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        payload = None
    if isinstance(payload, dict):
        return [payload]
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    events: list[dict[str, object]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            events.append(item)
    return events


def _cost_from_usage(value: object) -> float:
    if not isinstance(value, dict):
        return 0.0
    for key in ("total_cost_usd", "cost_usd", "total_cost"):
        if key in value:
            return _as_float(value[key])
    return 0.0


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


def resolve_resume_session(
    worktree: Path,
    prompt: str,
    stored_session_id: str | None,
    stored_provider: str | None,
    target_provider: str,
) -> tuple[str | None, str, bool]:
    """Return ``(effective_resume_id, effective_prompt, switched_backend)``.

    - No stored session id: nothing to resume.
    - A stored id with an empty provider is legacy data; v0.5.0 is the first
      release with multiple backends, so the only possible writer was Claude.
    - When the stored provider differs from the target provider the native
      resume id is dropped (never leak a foreign id into another CLI) and the
      worktree handoff is injected into the prompt once.
    """
    if not stored_session_id:
        return None, prompt, False
    effective_provider = str(stored_provider or "").strip().lower() or "claude"
    target = str(target_provider or "").strip().lower()
    if effective_provider == target:
        return stored_session_id, prompt, False

    handoff = worktree / ".claimd-handoff.md"
    context = handoff.read_text(encoding="utf-8") if handoff.exists() else ""
    if context.strip():
        merged = f"Previous session handoff:\n{context}\n\nCurrent task:\n{prompt}"
    else:
        merged = prompt
    return None, merged, True


class _SubprocessRunner:
    """Shared subprocess plumbing: retries, timeout, handoff fallback, dead stdin."""

    provider = ""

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

    @property
    def binary(self) -> str:
        return runner_binary(self.provider)

    @property
    def model(self) -> str:
        return (
            self.model_override
            or getattr(self.cfg, "effective_runner_model", "")
            or getattr(self.cfg, "claude_model", "")
        )

    @property
    def max_turns(self) -> int:
        if self.max_turns_override is not None:
            return self.max_turns_override
        return (
            getattr(self.cfg, "effective_runner_max_turns", 0)
            or getattr(self.cfg, "claude_max_turns", 80)
        )

    @property
    def timeout_sec(self) -> int:
        return (
            getattr(self.cfg, "effective_runner_timeout_sec", 0)
            or getattr(self.cfg, "claude_timeout_sec", 5100)
        )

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
                print(
                    f"[claimd] transient runner failure; retrying in {delay}s: {exc}"[:600],
                    file=sys.stderr,
                )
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
            timeout=self.timeout_sec,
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
            raise RuntimeError(f"{self.binary} exited {result.returncode}: {detail[-4000:]}")
        return self._parse_output(result.stdout)

    def _build_command(self, prompt: str, resume_session: str | None) -> list[str]:
        raise NotImplementedError

    def _parse_output(self, stdout: str) -> RunnerResult:
        raise NotImplementedError


class ClaudeRunner(_SubprocessRunner):
    provider = "claude"

    def _build_command(self, prompt: str, resume_session: str | None) -> list[str]:
        cfg = self.cfg
        cmd = [
            "claude", "-p", prompt, "--output-format", "json",
            "--max-turns", str(self.max_turns),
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
        if self.model:
            cmd.extend(["--model", self.model])
        for extra in getattr(cfg, "runner_extra_args", []):
            cmd.append(extra)
        if resume_session:
            cmd.extend(["--resume", resume_session])
        return cmd

    def _parse_output(self, stdout: str) -> RunnerResult:
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                "claude returned non-JSON output: "
                f"stdout={stdout[-1000:]!r}"
            ) from exc
        return RunnerResult(
            payload.get("session_id"),
            str(payload.get("result", "")).strip(),
            _as_float(payload.get("total_cost_usd")),
            _as_int(payload.get("num_turns")),
            self.provider,
        )


class CodexRunner(_SubprocessRunner):
    provider = "codex"

    def _build_command(self, prompt: str, resume_session: str | None) -> list[str]:
        sandbox = "read-only" if self.read_only else "workspace-write"
        cmd = ["codex", "exec", "--json", "--sandbox", sandbox]
        if self.model:
            cmd.extend(["--model", self.model])
        cmd.extend(getattr(self.cfg, "runner_extra_args", []))
        if resume_session:
            cmd.extend(["resume", resume_session])
        cmd.append(prompt)
        return cmd

    def _parse_output(self, stdout: str) -> RunnerResult:
        events = _json_events(stdout)
        if not events:
            raise RuntimeError(f"codex returned no JSON events: {stdout[-1000:]!r}")
        session_id: str | None = None
        summary = ""
        turns = 0
        cost = 0.0
        for event in events:
            kind = str(event.get("type") or "")
            if kind == "thread.started":
                session_id = str(event.get("thread_id") or "") or session_id
            elif kind == "item.completed":
                item = event.get("item")
                if isinstance(item, dict) and item.get("type") == "agent_message":
                    summary = str(item.get("text") or "").strip()
            elif kind == "turn.completed":
                turns += 1
                cost += _cost_from_usage(event.get("usage"))
        if not summary:
            raise RuntimeError(f"codex returned no agent_message event: {stdout[-1000:]!r}")
        return RunnerResult(session_id, summary, cost, turns, self.provider)


class AntigravityRunner(_SubprocessRunner):
    """Google Antigravity CLI (``agy``).

    ``--output-format stream-json`` emits NDJSON: one ``init`` event, zero or
    more ``step_update`` events (each ``agent_response`` may carry a partial
    ``text_delta``), and one terminal ``result`` event whose ``response`` is
    the authoritative turn text.
    """

    provider = "antigravity"

    def _build_command(self, prompt: str, resume_session: str | None) -> list[str]:
        cmd = ["agy", "-p", prompt, "--output-format", "stream-json"]
        if self.model:
            cmd.extend(["--model", self.model])
        if self.read_only:
            # Planning/triage must not touch the worktree.
            cmd.extend(["--mode", "plan"])
        else:
            # Headless repair runs cannot answer permission prompts.
            cmd.append("--dangerously-skip-permissions")
        cmd.extend(getattr(self.cfg, "runner_extra_args", []))
        if resume_session:
            cmd.extend(["--conversation", resume_session])
        return cmd

    def _parse_output(self, stdout: str) -> RunnerResult:
        events = _json_events(stdout)
        if not events:
            raise RuntimeError(f"agy returned no JSON events: {stdout[-1000:]!r}")
        session_id: str | None = None
        deltas: list[str] = []
        result: dict[str, object] | None = None
        for event in events:
            kind = str(event.get("event") or "")
            if kind == "init":
                init = event.get("init")
                if isinstance(init, dict) and init.get("conversation_id"):
                    session_id = str(init["conversation_id"]) or session_id
            elif kind == "step_update":
                step = event.get("step_update")
                if (
                    isinstance(step, dict)
                    and step.get("step_type") == "agent_response"
                    and isinstance(step.get("text_delta"), str)
                    and step["text_delta"]
                ):
                    deltas.append(str(step["text_delta"]))
            elif kind == "result":
                payload = event.get("result")
                if isinstance(payload, dict):
                    result = payload
        if result is None:
            raise RuntimeError(f"agy returned no result event: {stdout[-1000:]!r}")
        status = str(result.get("status") or "").upper()
        if status and status != "SUCCESS":
            detail = result.get("error") or result.get("response") or status
            raise RuntimeError(f"agy run ended with status {status}: {detail}")
        if result.get("conversation_id"):
            session_id = str(result["conversation_id"]) or session_id
        summary = str(result.get("response") or "").strip()
        if not summary:
            summary = "".join(deltas).strip()
        if not summary:
            raise RuntimeError(f"agy returned an empty response: {stdout[-1000:]!r}")
        return RunnerResult(
            session_id,
            summary,
            _cost_from_usage(result.get("usage")),
            _as_int(result.get("num_turns")),
            self.provider,
        )


RUNNER_REGISTRY: dict[str, Type[AgentRunner]] = {}
RUNNER_BINARIES = {"claude": "claude", "codex": "codex", "antigravity": "agy"}
# The former `gemini` provider was retired: Google shut down the personal
# Gemini Code Assist OAuth flow that `gemini -p` depended on. Old configs keep
# working by resolving the deprecated name to the Antigravity adapter.
PROVIDER_ALIASES = {"gemini": "antigravity"}


def normalize_provider(provider: str) -> str:
    normalized = str(provider or "").strip().lower()
    return PROVIDER_ALIASES.get(normalized, normalized)


def register_runner(name: str, cls: Type[AgentRunner]) -> None:
    """Register an adapter class under a normalized provider name."""
    RUNNER_REGISTRY[str(name).strip().lower()] = cls


def runner_binary(provider: str) -> str:
    """CLI executable name for ``claimd doctor`` and error messages."""
    normalized = normalize_provider(provider)
    return RUNNER_BINARIES.get(normalized, normalized)


def available_providers() -> tuple[str, ...]:
    return tuple(RUNNER_REGISTRY)


register_runner("claude", ClaudeRunner)
register_runner("codex", CodexRunner)
register_runner("antigravity", AntigravityRunner)


def create_runner(
    cfg: Config,
    read_only: bool = False,
    model_override: str = "",
    max_turns_override: int | None = None,
    provider_override: str = "",
) -> AgentRunner:
    provider = normalize_provider(provider_override or cfg.runner_provider or "claude")
    cls = RUNNER_REGISTRY.get(provider)
    if cls is None:
        raise ValueError(
            f"Unsupported runner provider {provider!r}; "
            f"available: {', '.join(sorted(RUNNER_REGISTRY))}"
        )
    return cls(
        cfg,
        read_only=read_only,
        model_override=model_override,
        max_turns_override=max_turns_override,
    )
