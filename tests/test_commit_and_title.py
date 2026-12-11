from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from claimd.worker import (
    branch_has_fix_commit,
    clean_issue_title,
    commit_working_tree_if_dirty,
    completion_commit_message,
    infer_commit_type,
    resolve_prompt_language,
)


def git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, text=True, encoding="utf-8", errors="replace",
        capture_output=True, check=True,
    )
    return result.stdout.strip()


class CommitAndTitleTests(unittest.TestCase):
    def test_clean_issue_title_removes_prefixes_and_issue_suffix(self) -> None:
        self.assertEqual(
            clean_issue_title("[Bug] [CI Broken] fix(api): token expired (#153)", 153),
            "token expired",
        )
        self.assertEqual(clean_issue_title("", 153), "resolve issue #153")

    def test_only_first_completion_commit_uses_fix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / "origin.git"
            seed = root / "seed"
            wt = root / "worker"
            subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
            subprocess.run(["git", "clone", str(origin), str(seed)], check=True, capture_output=True)
            git(seed, "config", "user.name", "Test User")
            git(seed, "config", "user.email", "test@example.invalid")
            (seed / "README.md").write_text("base\n", encoding="utf-8")
            git(seed, "add", "README.md")
            git(seed, "commit", "-m", "chore: base")
            git(seed, "branch", "-M", "main")
            git(seed, "push", "-u", "origin", "main")
            subprocess.run(["git", "clone", str(origin), str(wt)], check=True, capture_output=True)
            git(wt, "config", "user.name", "Test User")
            git(wt, "config", "user.email", "test@example.invalid")
            git(wt, "checkout", "-b", "agent/issue-153")

            (wt / "fix.txt").write_text("fix\n", encoding="utf-8")
            subject, body = completion_commit_message(wt, "fix", 153, "[Bug] fix: token expired", 0)
            self.assertEqual(subject, "fix: token expired")
            self.assertEqual(body, "Refs #153")
            commit_working_tree_if_dirty(wt, subject, body)
            self.assertTrue(branch_has_fix_commit(wt))

            (wt / "gate.txt").write_text("gate\n", encoding="utf-8")
            gate_subject, _ = completion_commit_message(wt, "resume_decision", 153, "token expired", 0)
            self.assertTrue(gate_subject.startswith("chore(claimd):"))
            commit_working_tree_if_dirty(wt, gate_subject)

            (wt / "review.txt").write_text("review\n", encoding="utf-8")
            review_subject, _ = completion_commit_message(wt, "resume_pr", 153, "token expired", 2)
            self.assertEqual(review_subject, "chore(claimd): address CI and review feedback for #153 (round 2)")
            commit_working_tree_if_dirty(wt, review_subject)

            subjects = git(wt, "log", "--format=%s", "origin/main..HEAD").splitlines()
            self.assertEqual(sum(s.startswith("fix:") for s in subjects), 1)
            self.assertEqual(sum(s.startswith("chore(claimd):") for s in subjects), 2)

    def test_infer_commit_type_from_title_and_labels(self) -> None:
        self.assertEqual(infer_commit_type("feat(cli): add --json"), "feat")
        self.assertEqual(infer_commit_type("[Enhancement] expose json", ["enhancement"]), "feat")
        self.assertEqual(infer_commit_type("Fix crash on startup"), "fix")
        self.assertEqual(infer_commit_type("Improve docs"), "fix")

    def test_resolve_prompt_language_auto(self) -> None:
        self.assertEqual(resolve_prompt_language("auto", "Add --json flag", "English body"), "en")
        self.assertEqual(resolve_prompt_language("auto", "新增 JSON 输出", "中文正文"), "zh")
        self.assertEqual(resolve_prompt_language("en", "中文标题", "中文正文"), "en")
        self.assertEqual(resolve_prompt_language("zh", "English only", "body"), "zh")
        self.assertEqual(resolve_prompt_language("bogus", "中文标题", ""), "zh")

    def test_enhancement_issue_opens_feat_commit_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / "origin.git"
            seed = root / "seed"
            wt = root / "worker"
            subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
            subprocess.run(["git", "clone", str(origin), str(seed)], check=True, capture_output=True)
            git(seed, "config", "user.name", "Test User")
            git(seed, "config", "user.email", "test@example.invalid")
            (seed / "README.md").write_text("base\n", encoding="utf-8")
            git(seed, "add", "README.md")
            git(seed, "commit", "-m", "chore: base")
            git(seed, "branch", "-M", "main")
            git(seed, "push", "-u", "origin", "main")
            subprocess.run(["git", "clone", str(origin), str(wt)], check=True, capture_output=True)
            git(wt, "config", "user.name", "Test User")
            git(wt, "config", "user.email", "test@example.invalid")
            git(wt, "checkout", "-b", "agent/issue-153")

            (wt / "feature.txt").write_text("feat\n", encoding="utf-8")
            subject, body = completion_commit_message(
                wt, "fix", 153, "feat(cli): add --json flag", 0, labels=["enhancement"]
            )
            self.assertEqual(subject, "feat: add --json flag")
            self.assertEqual(body, "Refs #153")
            commit_working_tree_if_dirty(wt, subject, body)

            (wt / "followup.txt").write_text("follow\n", encoding="utf-8")
            followup, _ = completion_commit_message(wt, "resume_decision", 153, "add --json flag", 0)
            self.assertTrue(followup.startswith("chore(claimd):"))
            commit_working_tree_if_dirty(wt, followup)

            subjects = git(wt, "log", "--format=%s", "origin/main..HEAD").splitlines()
            self.assertEqual(sum(s.startswith("feat:") for s in subjects), 1)
            self.assertEqual(sum(s.startswith("chore(claimd):") for s in subjects), 1)


if __name__ == "__main__":
    unittest.main()
