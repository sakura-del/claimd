from __future__ import annotations

import argparse
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from claimd import cli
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
            code, output = _run_stdout(cli.command_init, args)
            self.assertEqual(code, 0)
            normalized = output.replace("\\", "/")
            self.assertIn("[OK] .github/PULL_REQUEST_TEMPLATE.md", normalized)
            self.assertTrue((repo / ".github" / "ISSUE_TEMPLATE" / "01-bug-report.yml").exists())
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


if __name__ == "__main__":
    unittest.main()
