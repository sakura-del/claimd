from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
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


if __name__ == "__main__":
    unittest.main()
