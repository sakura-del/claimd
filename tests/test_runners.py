from __future__ import annotations

import argparse
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from claimd import cli
from claimd.config import Config, load_config
from claimd.db import TaskStore
from claimd.runners import (
    AntigravityRunner,
    CodexRunner,
    RunnerResult,
    available_providers,
    create_runner,
    normalize_provider,
    register_runner,
    resolve_resume_session,
    runner_binary,
)


def _cfg(root: Path, **kwargs: object) -> Config:
    return Config(repo_root=root, **kwargs)


class ResolveResumeSessionTests(unittest.TestCase):
    def test_no_session_never_resumes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            resume, prompt, switched = resolve_resume_session(
                Path(tmp), "task", None, None, "codex"
            )
            self.assertIsNone(resume)
            self.assertEqual(prompt, "task")
            self.assertFalse(switched)

    def test_same_provider_resumes_native_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            resume, prompt, switched = resolve_resume_session(
                Path(tmp), "task", "sid-1", "codex", "codex"
            )
            self.assertEqual(resume, "sid-1")
            self.assertEqual(prompt, "task")
            self.assertFalse(switched)

    def test_legacy_row_without_provider_is_treated_as_claude(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            resume, _, switched = resolve_resume_session(
                Path(tmp), "task", "old-claude-id", None, "claude"
            )
            self.assertEqual(resume, "old-claude-id")
            self.assertFalse(switched)

    def test_legacy_row_switching_to_codex_drops_id_and_injects_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            worktree = Path(tmp)
            (worktree / ".claimd-handoff.md").write_text(
                "handoff context", encoding="utf-8"
            )
            resume, prompt, switched = resolve_resume_session(
                worktree, "task", "old-claude-id", None, "codex"
            )
            self.assertIsNone(resume)
            self.assertTrue(switched)
            self.assertIn("handoff context", prompt)
            self.assertEqual(prompt.count("handoff context"), 1)

    def test_switch_without_handoff_still_skips_native_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            resume, prompt, switched = resolve_resume_session(
                Path(tmp), "task", "123", "fake_a", "fake_b"
            )
            self.assertIsNone(resume)
            self.assertTrue(switched)
            self.assertEqual(prompt, "task")


class FakeRunnerA:
    provider = "fake_a"

    def __init__(self, cfg: Config, read_only: bool = False,
                 model_override: str = "", max_turns_override: int | None = None):
        self.cfg = cfg
        self.read_only = read_only
        self.calls: list[tuple[str, str | None]] = []

    def invoke(self, worktree: Path, prompt: str, resume_session: str | None,
               env: dict[str, str]) -> RunnerResult:
        self.calls.append((prompt, resume_session))
        return RunnerResult("123", "from-a", 0.0, 1, self.provider)


class FakeRunnerB(FakeRunnerA):
    provider = "fake_b"

    def invoke(self, worktree: Path, prompt: str, resume_session: str | None,
               env: dict[str, str]) -> RunnerResult:
        self.calls.append((prompt, resume_session))
        return RunnerResult("456", "from-b", 0.0, 1, self.provider)


class CrossBackendSwitchContractTests(unittest.TestCase):
    """The #25 scenario: two CLIs both accept "123" as a resume id."""

    def test_switching_backend_never_leaks_previous_session_id(self) -> None:
        register_runner("fake_a", FakeRunnerA)
        register_runner("fake_b", FakeRunnerB)
        with tempfile.TemporaryDirectory() as tmp:
            worktree = Path(tmp)
            cfg_a = _cfg(worktree, runner_provider="fake_a")
            runner_a = create_runner(cfg_a)
            first = runner_a.invoke(worktree, "round 1", None, {})
            self.assertEqual(first.session_id, "123")
            (worktree / ".claimd-handoff.md").write_text(
                "round 1 summary", encoding="utf-8"
            )

            resume, prompt, switched = resolve_resume_session(
                worktree, "round 2", "123", "fake_a", "fake_b"
            )
            self.assertIsNone(resume)
            self.assertTrue(switched)
            cfg_b = _cfg(worktree, runner_provider="fake_b")
            runner_b = create_runner(cfg_b)
            second = runner_b.invoke(worktree, prompt, resume, {})
            self.assertEqual(second.session_id, "456")
            self.assertEqual(second.provider, "fake_b")
            self.assertIsNone(runner_b.calls[0][1])
            self.assertNotIn("123", runner_b.calls[0][0])

            resume3, prompt3, switched3 = resolve_resume_session(
                worktree, "round 3", "456", "fake_b", "fake_b"
            )
            self.assertEqual(resume3, "456")
            self.assertFalse(switched3)
            self.assertEqual(prompt3.count("round 1 summary"), 0)

    def test_registry_exposes_builtin_and_custom_providers(self) -> None:
        self.assertTrue({"claude", "codex", "antigravity"}.issubset(set(available_providers())))
        self.assertEqual(runner_binary("codex"), "codex")
        self.assertEqual(runner_binary("antigravity"), "agy")

    def test_deprecated_gemini_provider_resolves_to_antigravity(self) -> None:
        self.assertEqual(normalize_provider("gemini"), "antigravity")
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(Path(tmp), runner_provider="gemini")
            self.assertIsInstance(create_runner(cfg), AntigravityRunner)


class CodexRunnerTests(unittest.TestCase):
    def test_command_read_only_and_write_sandbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(Path(tmp), runner_model="gpt-5")
            read_only = CodexRunner(cfg, read_only=True)._build_command("fix", None)
            self.assertEqual(read_only[:5], ["codex", "exec", "--json", "--sandbox", "read-only"])
            self.assertIn("fix", read_only)
            write = CodexRunner(cfg)._build_command("fix", None)
            self.assertEqual(write[4], "workspace-write")
            self.assertEqual(write[5:7], ["--model", "gpt-5"])

    def test_resume_subcommand(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(Path(tmp))
            cmd = CodexRunner(cfg)._build_command("fix", "thread-1")
            self.assertEqual(cmd[-3:], ["resume", "thread-1", "fix"])

    def test_parse_jsonl_events(self) -> None:
        stdout = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "th_1"}),
            json.dumps({"type": "turn.started"}),
            json.dumps({"type": "item.completed",
                        "item": {"type": "agent_message", "text": "done"}}),
            json.dumps({"type": "turn.completed",
                        "usage": {"total_cost_usd": 0.25, "input_tokens": 10}}),
        ])
        result = CodexRunner(_cfg(Path(".")))._parse_output(stdout)
        self.assertEqual(result.session_id, "th_1")
        self.assertEqual(result.summary, "done")
        self.assertEqual(result.num_turns, 1)
        self.assertAlmostEqual(result.cost_usd, 0.25)
        self.assertEqual(result.provider, "codex")

    def test_missing_agent_message_is_an_error(self) -> None:
        stdout = json.dumps({"type": "thread.started", "thread_id": "th_1"})
        with self.assertRaises(RuntimeError):
            CodexRunner(_cfg(Path(".")))._parse_output(stdout)


class AntigravityRunnerTests(unittest.TestCase):
    def test_command_read_only_and_write_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(Path(tmp))
            read_only = AntigravityRunner(cfg, read_only=True)._build_command("plan", None)
            self.assertEqual(read_only[:5], ["agy", "-p", "plan", "--output-format", "stream-json"])
            self.assertIn("--mode", read_only)
            self.assertEqual(read_only[read_only.index("--mode") + 1], "plan")
            self.assertNotIn("--dangerously-skip-permissions", read_only)
            write = AntigravityRunner(cfg)._build_command("fix", None)
            self.assertIn("--dangerously-skip-permissions", write)
            self.assertNotIn("--mode", write)

    def test_model_and_resume_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(Path(tmp), runner_model="gemini-4-hydrogen-high")
            cmd = AntigravityRunner(cfg)._build_command("fix", "conv-1")
            self.assertIn("--model", cmd)
            self.assertEqual(cmd[cmd.index("--model") + 1], "gemini-4-hydrogen-high")
            self.assertEqual(cmd[-2:], ["--conversation", "conv-1"])

    def test_parse_stream_events_uses_result_response(self) -> None:
        stdout = "\n".join([
            json.dumps({"event": "init", "conversation_id": "conv-1",
                        "init": {"cwd": "/tmp", "tools": [], "permission_mode": "request-review"}}),
            json.dumps({"event": "step_update", "step_update": {
                "conversation_id": "conv-1", "step_index": 2, "state": "ACTIVE",
                "step_type": "agent_response", "text_delta": "Hel"}}),
            json.dumps({"event": "step_update", "step_update": {
                "conversation_id": "conv-1", "step_index": 2, "state": "DONE",
                "step_type": "agent_response", "text_delta": "lo\n"}}),
            json.dumps({"event": "result", "result": {
                "conversation_id": "conv-1", "status": "SUCCESS", "response": "Hello\n",
                "duration_seconds": 1.2, "num_turns": 1,
                "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}}}),
        ])
        result = AntigravityRunner(_cfg(Path(".")))._parse_output(stdout)
        self.assertEqual(result.session_id, "conv-1")
        self.assertEqual(result.summary, "Hello")
        self.assertEqual(result.num_turns, 1)
        self.assertEqual(result.cost_usd, 0.0)
        self.assertEqual(result.provider, "antigravity")

    def test_parse_concatenates_deltas_when_result_text_is_empty(self) -> None:
        stdout = "\n".join([
            json.dumps({"event": "step_update", "step_update": {
                "step_type": "agent_response", "text_delta": "par"}}),
            json.dumps({"event": "step_update", "step_update": {
                "step_type": "agent_response", "text_delta": "tial"}}),
            json.dumps({"event": "result", "result": {
                "conversation_id": "conv-2", "status": "SUCCESS", "response": ""}}),
        ])
        result = AntigravityRunner(_cfg(Path(".")))._parse_output(stdout)
        self.assertEqual(result.summary, "partial")
        self.assertEqual(result.session_id, "conv-2")

    def test_parse_error_status_raises(self) -> None:
        stdout = json.dumps({"event": "result", "result": {
            "conversation_id": "", "status": "ERROR", "response": "",
            "error": "authentication required"}})
        with self.assertRaises(RuntimeError) as ctx:
            AntigravityRunner(_cfg(Path(".")))._parse_output(stdout)
        self.assertIn("authentication required", str(ctx.exception))

    def test_missing_result_event_is_an_error(self) -> None:
        stdout = json.dumps({"event": "init", "conversation_id": "conv-1"})
        with self.assertRaises(RuntimeError):
            AntigravityRunner(_cfg(Path(".")))._parse_output(stdout)


class SessionProviderMigrationTests(unittest.TestCase):
    def test_existing_state_db_gains_session_provider_and_keeps_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.db"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE issue_tasks (
                    issue_number INTEGER PRIMARY KEY,
                    status TEXT NOT NULL,
                    epoch INTEGER NOT NULL DEFAULT 1,
                    worker_pgid INTEGER,
                    session_id TEXT,
                    worktree_path TEXT NOT NULL,
                    branch_name TEXT NOT NULL,
                    pr_number INTEGER,
                    last_handled_sha TEXT,
                    green_notified_sha TEXT,
                    fix_rounds INTEGER NOT NULL DEFAULT 0,
                    claimed_at INTEGER NOT NULL,
                    warned_at INTEGER,
                    needs_decision_at INTEGER,
                    lease_until INTEGER NOT NULL,
                    takeover_at INTEGER,
                    updated_at INTEGER NOT NULL
                );
                INSERT INTO issue_tasks (
                    issue_number, status, session_id, worktree_path, branch_name,
                    claimed_at, lease_until, updated_at
                ) VALUES (7, 'NEEDS_DECISION', 'old-claude-id', '/tmp/wt', 'agent/issue-7', 1, 2, 3);
                """
            )
            conn.close()

            store = TaskStore(db_path)
            try:
                task = store.get_task(7)
                self.assertEqual(task["session_id"], "old-claude-id")
                self.assertIsNone(task["session_provider"])
                store.update_fields(7, session_provider="claude")
                self.assertEqual(store.get_task(7)["session_provider"], "claude")
            finally:
                store.close()


class RunnerConfigTests(unittest.TestCase):
    def test_legacy_values_fall_back_when_runner_section_is_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".claimd.toml").write_text(
                '[claude]\nmodel = "legacy-model"\ntimeout_sec = 120\nmax_turns = 33\n',
                encoding="utf-8",
            )
            cfg = load_config(root, env={})
            self.assertEqual(cfg.effective_runner_model, "legacy-model")
            self.assertEqual(cfg.effective_runner_timeout_sec, 120)
            self.assertEqual(cfg.effective_runner_max_turns, 33)

    def test_runner_section_overrides_and_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".claimd.toml").write_text(
                '[claude]\nmodel = "legacy"\ntimeout_sec = 120\nmax_turns = 33\n'
                '[runner]\nprovider = "codex"\nmodel = "gpt-5"\ntimeout_sec = 60\n'
                'max_turns = 10\nextra_args = ["--quiet"]\n'
                '[triage]\nprovider = "antigravity"\n',
                encoding="utf-8",
            )
            cfg = load_config(root, env={})
            self.assertEqual(cfg.runner_provider, "codex")
            self.assertEqual(cfg.effective_runner_model, "gpt-5")
            self.assertEqual(cfg.effective_runner_timeout_sec, 60)
            self.assertEqual(cfg.effective_runner_max_turns, 10)
            self.assertEqual(cfg.runner_extra_args, ["--quiet"])
            self.assertEqual(cfg.effective_triage_provider, "antigravity")

            env_cfg = load_config(root, env={"CLAIMD_RUNNER_PROVIDER": "ANTIGRAVITY"})
            self.assertEqual(env_cfg.runner_provider, "antigravity")


class TriageProviderTests(unittest.TestCase):
    def test_triage_uses_configured_provider(self) -> None:
        class FakeTriageRunner:
            provider = "fake_triage"

            def __init__(self, cfg: Config, read_only: bool = False,
                         model_override: str = "", max_turns_override: int | None = None):
                self.cfg = cfg
                self.read_only = read_only
                self.model_override = model_override
                self.max_turns_override = max_turns_override

        register_runner("fake_triage", FakeTriageRunner)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(
                Path(tmp),
                runner_provider="claude",
                triage_enabled=True,
                triage_provider="fake_triage",
                triage_model="review-model",
                triage_max_turns=7,
            )
            runner = create_runner(
                cfg,
                read_only=True,
                model_override=cfg.triage_model,
                max_turns_override=cfg.triage_max_turns,
                provider_override=cfg.effective_triage_provider,
            )
            self.assertIsInstance(runner, FakeTriageRunner)
            self.assertTrue(runner.read_only)
            self.assertEqual(runner.model_override, "review-model")
            self.assertEqual(runner.max_turns_override, 7)


class DoctorRunnerDetectionTests(unittest.TestCase):
    def _doctor_output(self, repo: Path) -> str:
        (repo / ".claimd.toml").write_text(
            '[repo]\nbot_login = "claimd-bot"\n[runner]\nprovider = "codex"\n',
            encoding="utf-8",
        )
        fake_run = MagicMock(return_value=MagicMock(returncode=0, stdout="ok\n", stderr=""))
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with patch("claimd.cli.shutil.which", return_value="/usr/bin/tool"), \
                patch("claimd.cli._run", fake_run), \
                patch("claimd.cli.get_authenticated_login", return_value="claimd-bot"), \
                patch("claimd.cli.sys.platform", "win32"), \
                redirect_stdout(buf):
            cli.command_doctor(argparse.Namespace(repo=str(repo)))
        return buf.getvalue()

    def test_doctor_checks_configured_backend_binary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = self._doctor_output(Path(tmp))
            self.assertIn("[OK] runner (codex)", output)
            self.assertIn("codex --version", output)
            self.assertNotIn("runner (claude)", output)


if __name__ == "__main__":
    unittest.main()
