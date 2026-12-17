from __future__ import annotations

import argparse
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from claimd import cli
from claimd.db import TaskStore
from claimd.templates import render_codeowners, write_github_templates


def _run_stdout(fn, *args, **kwargs) -> tuple[int, str]:
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        code = fn(*args, **kwargs)
    return code, buffer.getvalue()


class TemplateTests(unittest.TestCase):
    def test_templates_are_written_once_and_triage_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            results = write_github_templates(
                repo, owner_repo="sakura-del/claimd", maintainers=["@sakura-del"]
            )
            self.assertEqual([status for status, _ in results], ["OK"] * 5)
            bug = (repo / ".github" / "ISSUE_TEMPLATE" / "01-bug-report.yml").read_text(encoding="utf-8")
            self.assertIn("status:triage", bug)
            self.assertNotIn("status:claim-ready", bug)
            config = (repo / ".github" / "ISSUE_TEMPLATE" / "config.yml").read_text(encoding="utf-8")
            self.assertIn("blank_issues_enabled: false", config)
            self.assertIn("https://github.com/sakura-del/claimd/discussions", config)
            owners = (repo / ".github" / "CODEOWNERS").read_text(encoding="utf-8")
            self.assertIn("* @sakura-del", owners)

            second = write_github_templates(repo)
            self.assertEqual([status for status, _ in second], ["SKIP"] * 5)

    def test_codeowners_placeholder_without_maintainers(self) -> None:
        text = render_codeowners([])
        self.assertIn("#", text)
        active = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
        self.assertEqual(active, [])


class CliTests(unittest.TestCase):
    def test_init_with_templates_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            args = argparse.Namespace(
                repo=str(repo), with_templates=True, with_claude_md=False, init_labels=False
            )
            # No network in unit tests: pretend gh is absent so template rendering
            # falls back to the maintainers-only CODEOWNERS placeholder.
            with patch("claimd.cli.shutil.which", return_value=None):
                code, output = _run_stdout(cli.command_init, args)
            self.assertEqual(code, 0)
            normalized = output.replace("\\", "/")
            self.assertIn("[OK] .github/PULL_REQUEST_TEMPLATE.md", normalized)
            self.assertTrue((repo / ".github" / "ISSUE_TEMPLATE" / "01-bug-report.yml").exists())
            with patch("claimd.cli.shutil.which", return_value=None):
                code, output = _run_stdout(cli.command_init, args)
            self.assertEqual(code, 0)
            self.assertIn("[SKIP] .github/PULL_REQUEST_TEMPLATE.md", output.replace("\\", "/"))

    def test_repo_argument_is_resolved_to_absolute(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "rel").mkdir()
            previous = Path.cwd()
            os.chdir(root)
            try:
                with patch.dict(os.environ, {}, clear=False):
                    code = cli.main(["-C", "rel", "status"])
                    resolved = os.environ.get("CLAIMD_REPO_ROOT", "")
                self.assertEqual(code, 0)
                self.assertTrue(Path(resolved).is_absolute())
                self.assertEqual(Path(resolved), (root / "rel").resolve())
            finally:
                os.chdir(previous)
                os.environ.pop("CLAIMD_REPO_ROOT", None)


class StatusJsonTests(unittest.TestCase):
    def _status(self, repo: Path, runtime: Path, as_json: bool) -> tuple[int, str]:
        args = argparse.Namespace(repo=str(repo), json=as_json)
        # The test runner may export CLAIMD_RUNTIME_DIR; keep each case isolated.
        with patch.dict(os.environ, {"CLAIMD_RUNTIME_DIR": str(runtime)}):
            return _run_stdout(cli.command_status, args)

    def test_missing_db_emits_valid_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            code, output = self._status(repo, repo / ".claimd", as_json=True)
            self.assertEqual(code, 0)
            payload = json.loads(output)
            self.assertEqual(payload["tasks"], [])
            self.assertEqual(payload["daemon"]["active_workers"], 0)
            self.assertEqual(payload["daemon"]["closed_tasks"], 0)
            self.assertIn("max_workers", payload["daemon"])
            self.assertIn("db_path", payload["daemon"])

    def test_empty_db_emits_empty_task_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            runtime = repo / ".claimd"
            runtime.mkdir()
            TaskStore(runtime / "state.db").close()
            code, output = self._status(repo, runtime, as_json=True)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(output)["tasks"], [])

    def test_populated_rows_include_required_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            runtime = repo / ".claimd"
            runtime.mkdir()
            store = TaskStore(runtime / "state.db")
            try:
                store.try_claim_issue(42, repo, [], lease_sec=600)
                store.update_fields(42, status="PR_OPENED", pr_number=99)
                task = store.get_task(42)
            finally:
                store.close()

            code, output = self._status(repo, runtime, as_json=True)
            self.assertEqual(code, 0)
            payload = json.loads(output)
            self.assertEqual(len(payload["tasks"]), 1)
            entry = payload["tasks"][0]
            self.assertEqual(
                set(entry),
                {
                    "issue_number", "status", "phase", "phase_detail", "phase_updated_at",
                    "pr_number", "epoch", "updated_at",
                    "total_cost_usd", "total_turns", "task_provider",
                },
            )
            self.assertEqual(entry["issue_number"], 42)
            self.assertEqual(entry["status"], "PR_OPENED")
            self.assertEqual(entry["pr_number"], 99)
            self.assertEqual(entry["epoch"], 1)
            self.assertEqual(entry["updated_at"], task["updated_at"])
            self.assertEqual(entry["total_cost_usd"], 0.0)
            self.assertEqual(entry["total_turns"], 0)
            self.assertIsNone(entry["task_provider"])
            self.assertEqual(payload["daemon"]["daily_cost_usd"], 0.0)
            self.assertEqual(payload["daemon"]["runner"], "claude")

    def test_default_table_output_is_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            runtime = repo / ".claimd"
            code, output = self._status(repo, runtime, as_json=False)
            self.assertEqual(code, 0)
            self.assertIn("No claimd tasks yet", output)

            runtime.mkdir()
            store = TaskStore(runtime / "state.db")
            try:
                store.try_claim_issue(7, repo, [], lease_sec=600)
                store.update_fields(7, session_provider="codex")
            finally:
                store.close()
            code, output = self._status(repo, runtime, as_json=False)
            self.assertEqual(code, 0)
            self.assertIn("ISSUE | STATUS", output)
            self.assertIn("TASK PROVIDER", output)
            self.assertIn("codex", output)
            self.assertIn("Active workers:", output)
            with self.assertRaises(json.JSONDecodeError):
                json.loads(output)


class DoctorBotIdentityTests(unittest.TestCase):
    def _doctor_output(self, repo: Path, bot_login: str, gh_login: str,
                       maintainers: list[str]) -> str:
        toml = ["[repo]", f'bot_login = "{bot_login}"']
        if maintainers:
            toml.append("maintainers = [" + ", ".join(f'"{m}"' for m in maintainers) + "]")
        (repo / ".claimd.toml").write_text("\n".join(toml) + "\n", encoding="utf-8")
        fake_run = MagicMock(return_value=MagicMock(returncode=0, stdout="ok\n", stderr=""))
        with patch("claimd.cli.shutil.which", return_value="/usr/bin/tool"), \
                patch("claimd.cli._run", fake_run), \
                patch("claimd.cli.get_authenticated_login", return_value=gh_login), \
                patch("claimd.cli.sys.platform", "win32"):
            _, output = _run_stdout(cli.command_doctor, argparse.Namespace(repo=str(repo)))
        return output

    def test_doctor_warns_without_bot_login(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = self._doctor_output(Path(tmp), bot_login="", gh_login="sakura-del", maintainers=[])
            self.assertIn("[WARN] Bot identity", output)

    def test_doctor_warns_when_gh_login_mismatches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = self._doctor_output(
                Path(tmp), bot_login="claimd-bot", gh_login="sakura-del", maintainers=[]
            )
            self.assertIn("[WARN] Bot identity", output)
            self.assertIn("sakura-del", output)

    def test_doctor_warns_when_bot_is_also_maintainer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = self._doctor_output(
                Path(tmp), bot_login="claimd-bot", gh_login="claimd-bot",
                maintainers=["claimd-bot"],
            )
            self.assertIn("[WARN] Bot identity", output)

    def test_doctor_ok_for_isolated_machine_user(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = self._doctor_output(
                Path(tmp), bot_login="claimd-bot", gh_login="claimd-bot",
                maintainers=["sakura-del"],
            )
            self.assertIn("[OK] Bot identity", output)

    def test_doctor_warns_on_broad_classic_pat_scopes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".claimd.toml").write_text('[repo]\nbot_login = "claimd-bot"\n', encoding="utf-8")
            fake_run = MagicMock(
                return_value=MagicMock(
                    returncode=0,
                    stdout="Logged in\n  - Token scopes: 'repo', 'workflow', 'read:org'\n",
                    stderr="",
                )
            )
            with patch("claimd.cli.shutil.which", return_value="/usr/bin/tool"), \
                    patch("claimd.cli._run", fake_run), \
                    patch("claimd.cli.get_authenticated_login", return_value="claimd-bot"), \
                    patch("claimd.cli.sys.platform", "win32"):
                _, output = _run_stdout(cli.command_doctor, argparse.Namespace(repo=str(repo)))
            self.assertIn("[WARN] gh token scopes", output)
            self.assertIn("repo", output)
            self.assertIn("workflow", output)

    def test_doctor_no_scope_warning_for_fine_grained_pat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".claimd.toml").write_text('[repo]\nbot_login = "claimd-bot"\n', encoding="utf-8")
            fake_run = MagicMock(
                return_value=MagicMock(
                    returncode=0,
                    stdout="Logged in\n  - Token scopes: 'public_repo'\n",
                    stderr="",
                )
            )
            with patch("claimd.cli.shutil.which", return_value="/usr/bin/tool"), \
                    patch("claimd.cli._run", fake_run), \
                    patch("claimd.cli.get_authenticated_login", return_value="claimd-bot"), \
                    patch("claimd.cli.sys.platform", "win32"):
                _, output = _run_stdout(cli.command_doctor, argparse.Namespace(repo=str(repo)))
            self.assertNotIn("gh token scopes", output)


class SystemdInstallTests(unittest.TestCase):
    def test_working_directory_is_unquoted_absolute_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            home = Path(tmp) / "home"
            home.mkdir()
            args = argparse.Namespace(repo=str(repo), name="claimd-test")
            with patch("claimd.cli.sys.platform", "linux"), \
                    patch("claimd.cli.Path.home", return_value=home), \
                    patch("claimd.cli.shutil.which", return_value="/usr/local/bin/claimd"):
                code, _ = _run_stdout(cli.command_install_systemd, args)
            self.assertEqual(code, 0)

            unit_path = home / ".config" / "systemd" / "user" / "claimd-claimd-test.service"
            unit = unit_path.read_text(encoding="utf-8")
            working_dir_lines = [
                line for line in unit.splitlines() if line.startswith("WorkingDirectory=")
            ]
            self.assertEqual(len(working_dir_lines), 1)
            value = working_dir_lines[0].split("=", 1)[1]
            self.assertFalse(value.startswith('"'), f"WorkingDirectory must not be quoted: {value}")
            self.assertFalse(value.endswith('"'), f"WorkingDirectory must not be quoted: {value}")
            self.assertTrue(Path(value).is_absolute(), f"WorkingDirectory must be absolute: {value}")

            env_path_lines = [
                line for line in unit.splitlines() if line.startswith("EnvironmentFile=")
            ]
            self.assertEqual(len(env_path_lines), 1)
            env_value = env_path_lines[0].split("=", 1)[1]
            self.assertFalse(env_value.startswith('"'), f"EnvironmentFile must not be quoted: {env_value}")

            env = (home / ".config" / "claimd" / "claimd-test.env").read_text(encoding="utf-8")
            path_hints = [line for line in env.splitlines() if line.startswith("# PATH=")]
            self.assertEqual(len(path_hints), 1)
            self.assertIn(".local/bin", path_hints[0].replace("\\", "/"))

    def test_exec_start_token_quoting(self) -> None:
        self.assertEqual(cli._systemd_escape("/usr/local/bin/claimd"), "/usr/local/bin/claimd")
        self.assertEqual(cli._systemd_escape("/opt/my tools/claimd"), '"/opt/my tools/claimd"')


if __name__ == "__main__":
    unittest.main()
