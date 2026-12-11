from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from claimd.config import load_config
from claimd.gates import run_quality_and_escalation_gates


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class ConfigAndGateTests(unittest.TestCase):
    def test_toml_and_environment_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".claimd.toml").write_text(
                '[repo]\nbase_branch="develop"\nbranch_prefix="bot/"\n'
                '[daemon]\nmax_workers=3\n[gates]\nprotected_paths=["docs/","*.nix"]\n',
                encoding="utf-8",
            )
            cfg = load_config(repo, env={"CLAIMD_BASE_BRANCH": "main", "CLAIMD_MAX_WORKERS": "4"})
            self.assertEqual(cfg.base_branch, "main")
            self.assertEqual(cfg.branch_prefix, "bot/")
            self.assertEqual(cfg.max_concurrent_workers, 4)
            self.assertEqual(cfg.protected_paths, ["docs/", "*.nix"])
            self.assertEqual(cfg.runtime_dir, (repo / ".claimd").resolve())
            self.assertEqual(cfg.test_cmd, "")

    def test_paths_language_and_default_max_turns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".claimd.toml").write_text(
                '[paths]\nruntime_dir="rt"\nworktree_root="wt"\n'
                '[repo]\npr_language="en"\n',
                encoding="utf-8",
            )
            cfg = load_config(repo, env={})
            self.assertEqual(cfg.runtime_dir, (repo / "rt").resolve())
            self.assertEqual(cfg.worktree_root, (repo / "wt").resolve())
            self.assertEqual(cfg.pr_language, "en")
            self.assertEqual(cfg.claude_max_turns, 80)
            cfg2 = load_config(
                repo,
                env={
                    "CLAIMD_RUNTIME_DIR": str(repo / "rt2"),
                    "CLAIMD_PR_LANGUAGE": "zh",
                },
            )
            self.assertEqual(cfg2.runtime_dir, (repo / "rt2").resolve())
            self.assertEqual(cfg2.pr_language, "zh")

    def _branch_with_files(self, root: Path, names: list[str]) -> Path:
        wt = root / "wt"
        wt.mkdir()
        git(wt, "init", "-b", "main")
        git(wt, "config", "user.name", "Test User")
        git(wt, "config", "user.email", "test@example.invalid")
        (wt / "base.txt").write_text("base\n", encoding="utf-8")
        git(wt, "add", "base.txt")
        git(wt, "commit", "-m", "chore: base")
        git(wt, "remote", "add", "origin", str(wt))
        git(wt, "fetch", "origin", "+refs/heads/main:refs/remotes/origin/main")
        git(wt, "checkout", "-b", "agent/issue-1")
        for name in names:
            path = wt / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("changed\n", encoding="utf-8")
        git(wt, "add", ".")
        git(wt, "commit", "-m", "fix: change files")
        return wt

    def test_file_limit_returns_42_and_allow_flag_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = self._branch_with_files(Path(tmp), ["a.txt", "b.txt"])
            cfg = load_config(wt, env={})
            object.__setattr__(cfg, "max_changed_files", 1)
            code, message = run_quality_and_escalation_gates(cfg, wt, [], os.environ.copy())
            self.assertEqual(code, 42)
            self.assertIn("ESCALATION", message)
            code, _ = run_quality_and_escalation_gates(cfg, wt, ["allow:large-diff"], os.environ.copy())
            self.assertEqual(code, 0)

    def test_protected_glob_returns_42(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = self._branch_with_files(Path(tmp), ["docs/guide.md"])
            cfg = load_config(wt, env={})
            code, message = run_quality_and_escalation_gates(cfg, wt, [], os.environ.copy())
            self.assertEqual(code, 42)
            self.assertIn("allow:docs", message)

    def test_empty_branch_returns_10(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = self._branch_with_files(Path(tmp), ["a.txt"])
            git(wt, "reset", "--hard", "origin/main")
            cfg = load_config(wt, env={})
            code, message = run_quality_and_escalation_gates(cfg, wt, [], os.environ.copy())
            self.assertEqual(code, 10)
            self.assertIn("ERR_NO_CHANGES", message)

    def test_v020_fields_toml_and_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".claimd.toml").write_text(
                "[repo]\ntrusted_users=[\"alice\"]\nauto_assign_bot=true\nmaintainers=[\"@bob\"]\n"
                "[daemon]\nci_lookback_hours=6\n"
                "[gates]\nci_protected_paths=[\".github/\", \".ci/\"]\n",
                encoding="utf-8",
            )
            cfg = load_config(repo, env={})
            self.assertEqual(cfg.trusted_users, ["alice"])
            self.assertTrue(cfg.auto_assign_bot)
            self.assertEqual(cfg.maintainers, ["@bob"])
            self.assertEqual(cfg.ci_lookback_hours, 6)
            self.assertEqual(cfg.ci_protected_paths, [".github/", ".ci/"])
            cfg_env = load_config(
                repo,
                env={
                    "CLAIMD_TRUSTED_USERS": "carol,dave",
                    "CLAIMD_AUTO_ASSIGN_BOT": "false",
                    "CLAIMD_MAINTAINERS": "eve",
                    "CLAIMD_CI_PROTECTED_PATHS": ".github/",
                },
            )
            self.assertEqual(cfg_env.trusted_users, ["carol", "dave"])
            self.assertFalse(cfg_env.auto_assign_bot)
            self.assertEqual(cfg_env.maintainers, ["eve"])
            self.assertEqual(cfg_env.ci_protected_paths, [".github/"])

    def test_empty_numeric_env_placeholders_are_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(
                Path(tmp),
                env={
                    "CLAIMD_MAX_WORKERS": "",
                    "CLAIMD_CLAUDE_INVOKE_RETRIES": "  ",
                    "CLAIMD_DAEMON_POLL_INTERVAL": "",
                },
            )
            self.assertEqual(cfg.max_concurrent_workers, 2)
            self.assertEqual(cfg.claude_invoke_retries, 2)

    def test_explicit_repo_root_beats_global_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            target.mkdir()
            other = Path(tmp) / "other"
            other.mkdir()
            with unittest.mock.patch.dict(os.environ, {"CLAIMD_REPO_ROOT": str(other)}, clear=False):
                cfg = load_config(target)
                self.assertEqual(cfg.repo_root, target.resolve())
                cfg_env = load_config(target, env={"CLAIMD_REPO_ROOT": str(other)})
                self.assertEqual(cfg_env.repo_root, other.resolve())

    def test_github_workflow_needs_allow_ci(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = self._branch_with_files(Path(tmp), [".github/workflows/ci.yml"])
            cfg = load_config(wt, env={})
            code, message = run_quality_and_escalation_gates(cfg, wt, [], os.environ.copy())
            self.assertEqual(code, 42)
            self.assertIn("allow:ci", message)
            # allow:docs must NOT bypass the CI protection.
            code, message = run_quality_and_escalation_gates(
                cfg, wt, ["allow:docs"], os.environ.copy()
            )
            self.assertEqual(code, 42)
            self.assertIn("allow:ci", message)
            code, _ = run_quality_and_escalation_gates(
                cfg, wt, ["allow:ci"], os.environ.copy()
            )
            self.assertEqual(code, 0)

    def test_non_ascii_protected_path_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = self._branch_with_files(Path(tmp), ["docs/指南.md"])
            cfg = load_config(wt, env={})
            code, message = run_quality_and_escalation_gates(cfg, wt, [], os.environ.copy())
            self.assertEqual(code, 42)
            self.assertIn("allow:docs", message)


if __name__ == "__main__":
    unittest.main()
