from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import claimd.daemon as daemon
import claimd.worker as worker
from claimd.db import TaskStore
from claimd.runners import ClaudeRunner, create_runner


class FakeCfg(SimpleNamespace):
    def ensure_dirs(self) -> None:
        pass


def make_cfg(root: Path, **overrides) -> FakeCfg:
    base = dict(
        repo_root=root,
        db_path=root / "state.db",
        runtime_dir=root / "runtime",
        worktree_root=root / "worktrees",
        base_ref="origin/main",
        base_branch="main",
        branch_prefix="agent/",
        pr_language="zh",
        maintainers=[],
        trusted_users=[],
        review_bots=[],
        bot_github_login="claimd-bot",
        runner_provider="claude",
        max_concurrent_workers=2,
        lease_duration_sec=3600,
        failure_window_hours=24,
        max_failed_attempts=3,
        max_cost_per_issue_usd=0.0,
        max_daily_cost_usd=0.0,
        auto_assign_bot=False,
        auto_claim_ci_issues=False,
        poll_interval_sec=60,
        fix_rounds=0,
    )
    base.update(overrides)
    return FakeCfg(**base)


class PlanWorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.cfg = make_cfg(self.root)
        self.store = TaskStore(self.cfg.db_path)
        self.wt = self.root / "worktrees" / "issue-32"
        self.wt.mkdir(parents=True)
        self.claimed = self.store.try_claim_issue(32, self.cfg.worktree_root, [], 3600, "agent/")
        self.store.update_fields(
            32,
            branch_name="agent/issue-32",
            worktree_path=str(self.wt),
        )

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_plan_posts_plan_and_pauses_without_commit_or_push(self) -> None:
        issue = {
            "number": 32,
            "title": "Add plan mode",
            "body": "Design first.",
            "labels": [{"name": "mode:plan"}],
            "state": "OPEN",
        }
        with patch.object(worker, "load_config", return_value=self.cfg), patch.object(
            worker, "TaskStore", return_value=self.store
        ), patch.object(worker, "build_headless_env", return_value={}), patch.object(
            worker, "get_remote_branch_sha", return_value=""
        ), patch.object(
            worker, "get_issue_detail", return_value=issue
        ), patch.object(
            worker,
            "invoke_claude",
            return_value=("sid-plan", "## Plan\n- edit worker.py", 0.02, 4),
        ) as invoke, patch.object(
            worker, "write_handoff"
        ), patch.object(worker, "post_fsm_comment") as comment, patch.object(
            worker, "set_issue_status_label"
        ), patch.object(
            worker, "commit_working_tree_if_dirty"
        ) as commit, patch.object(
            worker, "safe_push_branch"
        ) as push:
            worker.execute_worker("plan", 32, self.claimed["epoch"])

        self.assertTrue(invoke.call_args.kwargs.get("read_only"))
        self.assertIsNone(invoke.call_args.kwargs.get("resume_session"))
        task = self.store.get_task(32)
        self.assertEqual(task["status"], "NEEDS_DECISION")
        self.assertEqual(task["session_id"], "sid-plan")
        self.assertIsNotNone(task["needs_decision_at"])
        self.assertAlmostEqual(self.store.sum_issue_cost(32), 0.02)
        bodies = [c.args[2] for c in comment.call_args_list]
        self.assertTrue(any("只读实施计划" in b and "## Plan" in b for b in bodies))
        commit.assert_not_called()
        push.assert_not_called()

    def test_plan_over_budget_does_not_commit_checkpoint(self) -> None:
        self.cfg.max_cost_per_issue_usd = 0.01
        issue = {
            "number": 32,
            "title": "Add plan mode",
            "body": "Design first.",
            "labels": [{"name": "mode:plan"}],
            "state": "OPEN",
        }
        with patch.object(worker, "load_config", return_value=self.cfg), patch.object(
            worker, "TaskStore", return_value=self.store
        ), patch.object(worker, "build_headless_env", return_value={}), patch.object(
            worker, "get_remote_branch_sha", return_value=""
        ), patch.object(
            worker, "get_issue_detail", return_value=issue
        ), patch.object(
            worker,
            "invoke_claude",
            return_value=("sid-plan", "## Plan", 0.5, 4),
        ), patch.object(worker, "write_handoff"), patch.object(
            worker, "post_fsm_comment"
        ), patch.object(worker, "set_issue_status_label"), patch.object(
            worker, "commit_working_tree_if_dirty"
        ) as commit, patch.object(
            worker, "safe_push_branch"
        ) as push:
            worker.execute_worker("plan", 32, self.claimed["epoch"])

        task = self.store.get_task(32)
        self.assertEqual(task["status"], "NEEDS_DECISION")
        commit.assert_not_called()
        push.assert_not_called()


class PlanDecisionResumeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.cfg = make_cfg(self.root)
        self.store = TaskStore(self.cfg.db_path)
        self.wt = self.root / "worktrees" / "issue-40"
        self.wt.mkdir(parents=True)
        claimed = self.store.try_claim_issue(40, self.cfg.worktree_root, [], 3600, "agent/")
        self.epoch = claimed["epoch"]
        self.store.update_fields(
            40,
            status="NEEDS_DECISION",
            branch_name="agent/issue-40",
            worktree_path=str(self.wt),
            session_id="sid-40",
        )

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def _detail(self, labels: list[str]) -> dict:
        return {"state": "OPEN", "labels": [{"name": lb} for lb in labels], "assignees": []}

    def test_waits_for_plan_label_removal_then_resumes(self) -> None:
        with patch.object(
            daemon, "get_issue_detail", return_value=self._detail(["mode:plan"])
        ), patch.object(daemon, "spawn_worker") as spawn, patch.object(
            daemon, "set_issue_status_label"
        ), patch.object(daemon, "post_fsm_comment"):
            daemon.scan_needs_decision(self.cfg, self.store, dry_run=False)
        spawn.assert_not_called()
        self.assertEqual(self.store.get_task(40)["status"], "NEEDS_DECISION")

        with patch.object(
            daemon, "get_issue_detail", return_value=self._detail([])
        ), patch.object(daemon, "spawn_worker") as spawn, patch.object(
            daemon, "set_issue_status_label"
        ), patch.object(daemon, "post_fsm_comment"):
            daemon.scan_needs_decision(self.cfg, self.store, dry_run=False)

        spawn.assert_called_once()
        self.assertEqual(spawn.call_args.kwargs.get("action"), "resume_decision")
        self.assertEqual(self.store.get_task(40)["status"], "CLAIMED")


class PlanClaimTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.cfg = make_cfg(self.root)
        self.store = TaskStore(self.cfg.db_path)

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_claim_ready_with_mode_plan_spawns_plan_action(self) -> None:
        item = {
            "number": 50,
            "title": "Plan me",
            "labels": [{"name": "mode:plan"}],
            "assignees": [],
        }
        with patch.object(daemon, "list_claim_ready_issues", return_value=[item]), patch.object(
            daemon, "has_human_assignee", return_value=False
        ), patch.object(daemon, "prepare_fresh_worktree", return_value=0), patch.object(
            daemon, "set_issue_status_label"
        ), patch.object(daemon, "post_fsm_comment"), patch.object(
            daemon, "spawn_worker"
        ) as spawn:
            daemon.scan_claimable_issues(self.cfg, self.store)

        spawn.assert_called_once()
        self.assertEqual(spawn.call_args.kwargs.get("action"), "plan")
        self.assertEqual(self.store.get_task(50)["status"], "CLAIMED")


class ReadOnlyRunnerTests(unittest.TestCase):
    def test_read_only_command_omits_edit_write_and_gate_commands(self) -> None:
        cfg = SimpleNamespace(
            claude_max_turns=80,
            claude_strict_mcp=False,
            claude_mcp_config=None,
            claude_model="",
            test_cmd="bash scripts/gate.sh",
            docs_cmd="bash scripts/docs.sh",
            custom_script="",
            runner_provider="claude",
        )
        read_only_cmd = ClaudeRunner(cfg, read_only=True)._build_command("prompt", None)
        self.assertNotIn("Edit", read_only_cmd)
        self.assertNotIn("Write", read_only_cmd)
        self.assertNotIn("Bash(uv run:*)", read_only_cmd)
        self.assertNotIn("Bash(pytest:*)", read_only_cmd)
        self.assertNotIn("Bash(npm run:*)", read_only_cmd)
        self.assertNotIn("Bash(alembic:*)", read_only_cmd)
        self.assertNotIn("Bash(bash scripts/gate.sh:*)", read_only_cmd)
        self.assertIn("Read", read_only_cmd)
        self.assertIn("Bash(git diff:*)", read_only_cmd)

        default_cmd = ClaudeRunner(cfg)._build_command("prompt", None)
        self.assertIn("Edit", default_cmd)
        self.assertIn("Bash(bash scripts/gate.sh:*)", default_cmd)

        self.assertTrue(getattr(create_runner(cfg, read_only=True), "read_only"))


if __name__ == "__main__":
    unittest.main()
