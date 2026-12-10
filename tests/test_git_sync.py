from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from claimd.worker import get_remote_branch_sha, safe_push_branch, sync_remote_human_commits


def git(cwd: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, text=True, encoding="utf-8", errors="replace",
        capture_output=True, check=check,
    )
    return result.stdout.strip()


class GitSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.origin = self.root / "origin.git"
        subprocess.run(["git", "init", "--bare", str(self.origin)], check=True, capture_output=True)
        seed = self.root / "seed"
        subprocess.run(["git", "clone", str(self.origin), str(seed)], check=True, capture_output=True)
        self._config(seed)
        (seed / "README.md").write_text("base\n", encoding="utf-8")
        (seed / "shared.txt").write_text("base\n", encoding="utf-8")
        git(seed, "add", ".")
        git(seed, "commit", "-m", "chore: base")
        git(seed, "branch", "-M", "main")
        git(seed, "push", "-u", "origin", "main")
        self.server = self.root / "server"
        self.human = self.root / "human"
        subprocess.run(["git", "clone", str(self.origin), str(self.server)], check=True, capture_output=True)
        subprocess.run(["git", "clone", str(self.origin), str(self.human)], check=True, capture_output=True)
        self._config(self.server)
        self._config(self.human)
        git(self.server, "checkout", "-b", "agent/issue-1")
        (self.server / "fix.txt").write_text("fix\n", encoding="utf-8")
        git(self.server, "add", "fix.txt")
        git(self.server, "commit", "-m", "fix: initial repair")
        git(self.server, "push", "-u", "origin", "agent/issue-1")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    @staticmethod
    def _config(path: Path) -> None:
        git(path, "config", "user.name", "Test User")
        git(path, "config", "user.email", "test@example.invalid")

    def _human_update(self, name: str, content: str, subject: str = "docs: human update") -> None:
        git(self.human, "fetch", "origin", "agent/issue-1")
        git(self.human, "checkout", "-B", "agent/issue-1", "origin/agent/issue-1")
        path = self.human / name
        path.write_text(content, encoding="utf-8")
        git(self.human, "add", name)
        git(self.human, "commit", "-m", subject)
        git(self.human, "push", "origin", "agent/issue-1")

    def test_non_conflicting_human_commit_is_rebased_and_injected(self) -> None:
        (self.server / "agent.txt").write_text("agent\n", encoding="utf-8")
        git(self.server, "add", "agent.txt")
        git(self.server, "commit", "-m", "chore(claimd): local checkpoint")
        self._human_update("human.txt", "human\n")
        ok, remote_sha, note = sync_remote_human_commits(self.server, "agent/issue-1", 1)
        self.assertTrue(ok)
        self.assertEqual(remote_sha, get_remote_branch_sha(self.server, "agent/issue-1"))
        self.assertIn("human update", note)
        subjects = git(self.server, "log", "--format=%s", "-3")
        self.assertIn("docs: human update", subjects)
        self.assertIn("chore(claimd): local checkpoint", subjects)
        self.assertTrue((self.server / "human.txt").exists())

    def test_conflicting_human_commit_suspends_without_rebase_state(self) -> None:
        (self.server / "shared.txt").write_text("agent line\n", encoding="utf-8")
        git(self.server, "add", "shared.txt")
        git(self.server, "commit", "-m", "chore(claimd): conflicting checkpoint")
        self._human_update("shared.txt", "human line\n")
        ok, _, note = sync_remote_human_commits(self.server, "agent/issue-1", 1)
        self.assertFalse(ok)
        self.assertIn("Rebase", note)
        self.assertFalse((self.server / ".git" / "rebase-merge").exists())
        self.assertEqual(git(self.server, "status", "--porcelain"), "")

    def test_stale_sha_never_overwrites_unexpected_remote_commit(self) -> None:
        initial_remote = get_remote_branch_sha(self.server, "agent/issue-1")
        self._human_update("shared.txt", "human line\n")
        human_remote = get_remote_branch_sha(self.server, "agent/issue-1")
        git(self.server, "reset", "--hard", "origin/main")
        (self.server / "shared.txt").write_text("agent line\n", encoding="utf-8")
        git(self.server, "add", "shared.txt")
        git(self.server, "commit", "-m", "fix: competing repair")
        pushed, error = safe_push_branch(
            self.server, "agent/issue-1", initial_remote, allow_leased_overwrite=True
        )
        self.assertFalse(pushed)
        self.assertTrue(error)
        self.assertEqual(get_remote_branch_sha(self.server, "agent/issue-1"), human_remote)


if __name__ == "__main__":
    unittest.main()
