from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from claimd import daemon, worker
from claimd.config import load_config
from claimd.db import TaskStore
from claimd.gh_client import FailedCheckLogs, FailedRunLog


def _open_pr_info(head_sha: str, *, failed: bool = False) -> dict:
    return {
        "state": "OPEN",
        "is_draft": True,
        "url": "https://example.invalid/pr",
        "head_sha": head_sha,
        "pushed_ts": int(time.time()) - 10,
        "checks_pending": False,
        "failed_checks": [{"name": "ci", "url": ""}] if failed else [],
        "review_bots_seen_head": True,
        "actionable_feedback": [],
    }


class DaemonCollabTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = load_config(self.root, env={})
        self.cfg.ensure_dirs()
        self.store = TaskStore(self.cfg.db_path)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _pr_task(self, issue_num: int, worktree: Path, pr_number: int) -> None:
        claimed = self.store.try_claim_issue(issue_num, self.root / "wts", [], 60)
        assert claimed is not None
        worktree.mkdir(parents=True, exist_ok=True)
        self.store.update_fields(
            issue_num,
            status="PR_OPENED",
            pr_number=pr_number,
            worktree_path=str(worktree),
            worker_pgid=None,
        )

    def test_auto_assign_bot_on_claim(self) -> None:
        object.__setattr__(self.cfg, "auto_assign_bot", True)
        object.__setattr__(self.cfg, "bot_github_login", "claimd-bot")
        candidates = [{"number": 11, "title": "x", "labels": [], "assignees": []}]
        with patch.object(daemon, "list_claim_ready_issues", return_value=candidates), \
                patch.object(daemon, "prepare_fresh_worktree", return_value=0), \
                patch.object(daemon, "spawn_worker") as spawn, \
                patch.object(daemon, "assign_issue") as assign, \
                patch.object(daemon, "set_issue_status_label"), \
                patch.object(daemon, "post_fsm_comment"):
            daemon.scan_claimable_issues(self.cfg, self.store)
        assign.assert_called_once_with(self.cfg.repo_root, 11, "claimd-bot")
        spawn.assert_called_once()
        self.assertEqual(spawn.call_args.kwargs.get("slot"), 0)

    def test_worktree_failure_rolls_back_to_released(self) -> None:
        candidates = [{"number": 12, "title": "x", "labels": [], "assignees": []}]
        comments: list[str] = []
        with patch.object(daemon, "list_claim_ready_issues", return_value=candidates), \
                patch.object(daemon, "prepare_fresh_worktree", side_effect=RuntimeError("fetch failed")), \
                patch.object(daemon, "spawn_worker") as spawn, \
                patch.object(daemon, "set_issue_status_label"), \
                patch.object(daemon, "post_fsm_comment", side_effect=lambda *a, **k: comments.append(a[2])):
            daemon.scan_claimable_issues(self.cfg, self.store)
        spawn.assert_not_called()
        task = self.store.get_task(12)
        assert task is not None
        self.assertEqual(task["status"], "RELEASED")
        self.assertTrue(any("Worktree 创建失败" in body for body in comments))

    def test_green_pr_requests_maintainers_and_cc(self) -> None:
        object.__setattr__(self.cfg, "maintainers", ["alice"])
        object.__setattr__(self.cfg, "bot_github_login", "claimd-bot")
        self._pr_task(21, self.root / "wt21", 55)
        comments: list[str] = []
        with patch.object(daemon, "get_issue_detail",
                          return_value={"state": "OPEN", "assignees": [], "labels": []}), \
                patch.object(daemon, "pause_for_human_takeover", return_value=False), \
                patch.object(daemon, "inspect_pr_status", return_value=_open_pr_info("sha1")), \
                patch.object(daemon, "request_pr_reviewers") as reviewers, \
                patch.object(daemon, "set_issue_status_label"), \
                patch.object(daemon, "run_gh"), \
                patch.object(daemon, "post_fsm_comment",
                             side_effect=lambda *a, **k: comments.append(a[2])):
            daemon.scan_open_prs(self.cfg, self.store)
        reviewers.assert_called_once_with(self.cfg.repo_root, 55, ["alice"], "claimd-bot")
        self.assertTrue(any("cc @alice" in body for body in comments))

    def test_missing_worktree_escalates_without_crash(self) -> None:
        worktree = self.root / "wt22"
        self._pr_task(22, worktree, 56)
        shutil.rmtree(worktree)
        comments: list[str] = []
        with patch.object(daemon, "get_issue_detail",
                          return_value={"state": "OPEN", "assignees": [], "labels": []}), \
                patch.object(daemon, "pause_for_human_takeover", return_value=False), \
                patch.object(daemon, "inspect_pr_status",
                             return_value=_open_pr_info("sha2", failed=True)), \
                patch.object(daemon, "spawn_worker") as spawn, \
                patch.object(daemon, "set_issue_status_label"), \
                patch.object(daemon, "run_gh"), \
                patch.object(
                    daemon,
                    "fetch_failed_check_logs",
                    return_value=FailedCheckLogs(ok=True, markdown="log"),
                ), \
                patch.object(daemon, "post_fsm_comment",
                             side_effect=lambda *a, **k: comments.append(a[2])):
            daemon.scan_open_prs(self.cfg, self.store)
        spawn.assert_not_called()
        task = self.store.get_task(22)
        assert task is not None
        self.assertEqual(task["status"], "NEEDS_DECISION")
        self.assertTrue(any("Worktree 已丢失" in body for body in comments))

    def test_decision_resume_respects_slot_limit(self) -> None:
        claimed = self.store.try_claim_issue(31, self.root / "wts", [], 60)
        assert claimed is not None
        wt = self.root / "wt31"
        wt.mkdir()
        self.store.update_fields(
            31, status="NEEDS_DECISION", worktree_path=str(wt), worker_pgid=None
        )
        with patch.object(daemon, "get_issue_detail",
                          return_value={"state": "OPEN", "assignees": [], "labels": []}), \
                patch.object(daemon, "has_human_assignee", return_value=False), \
                patch.object(self.store, "count_running_workers",
                             return_value=self.cfg.max_concurrent_workers), \
                patch.object(daemon, "spawn_worker") as spawn, \
                patch.object(daemon, "set_issue_status_label"), \
                patch.object(daemon, "post_fsm_comment"):
            daemon.scan_needs_decision(self.cfg, self.store)
        spawn.assert_not_called()
        task = self.store.get_task(31)
        assert task is not None
        self.assertEqual(task["status"], "NEEDS_DECISION")


class WorkerFailureHandlingTests(unittest.TestCase):
    def test_gate_released_is_reported_as_99(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = load_config(root, env={})
            cfg.ensure_dirs()
            store = TaskStore(cfg.db_path)
            try:
                claimed = store.try_claim_issue(41, root / "wts", [], 60)
                assert claimed is not None
                with patch.object(worker, "run_quality_and_escalation_gates",
                                  return_value=(1, "tests failed", )), \
                        patch.object(worker, "invoke_claude",
                                     return_value=("sid", "\nRELEASED: 放弃该任务", 0.0, 1)), \
                        patch.object(worker, "commit_working_tree_if_dirty") as commit:
                    code, output, _, _ = worker.run_gate_with_retries(
                        cfg, store, 41, claimed["epoch"], root, [], None, headless_env={}
                    )
                self.assertEqual(code, 99)
                self.assertIn("RELEASED", output)
                commit.assert_not_called()
            finally:
                store.close()

    def test_resume_pr_exception_preserves_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = load_config(root, env={})
            cfg.ensure_dirs()
            store = TaskStore(cfg.db_path)
            try:
                claimed = store.try_claim_issue(42, root / "wts", [], 60)
                assert claimed is not None
                wt = root / "wt42"
                wt.mkdir()
                store.update_fields(
                    42,
                    status="PR_OPENED",
                    pr_number=77,
                    worktree_path=str(wt),
                    branch_name="agent/issue-42",
                    worker_pgid=None,
                )
                detail = {"state": "OPEN", "labels": [], "title": "x", "body": "y"}
                with patch.object(worker, "load_config", return_value=cfg), \
                        patch.object(worker, "TaskStore", return_value=store), \
                        patch.object(worker, "get_remote_branch_sha", return_value=""), \
                        patch.object(worker, "build_headless_env", return_value={}), \
                        patch.object(worker, "get_issue_detail", return_value=detail), \
                        patch.object(worker, "sync_remote_human_commits",
                                     return_value=(True, "", "")), \
                        patch.object(worker, "invoke_claude",
                                     side_effect=RuntimeError("socket reset")), \
                        patch.object(worker, "transition_needs_decision") as needs, \
                        patch.object(worker, "transition_released") as released, \
                        patch.object(store, "record_worker_failure") as record:
                    with self.assertRaises(RuntimeError):
                        worker.execute_worker("resume_pr", 42, claimed["epoch"])
                needs.assert_called_once()
                self.assertTrue(needs.call_args.kwargs.get("skip_push"))
                released.assert_not_called()
                record.assert_not_called()
                self.assertTrue(wt.exists())
            finally:
                store.close()


class WorkerLifecycleLogTests(unittest.TestCase):
    """execute_worker must emit lifecycle logs (start/runner/gate/PR_OPENED) without secrets."""

    def test_lifecycle_logs_written_and_secrets_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = load_config(root, env={})
            cfg.ensure_dirs()
            store = TaskStore(cfg.db_path)
            try:
                claimed = store.try_claim_issue(43, root / "wts", [], 60)
                assert claimed is not None
                wt = root / "wt43"
                wt.mkdir()
                store.update_fields(
                    43,
                    status="CLAIMED",
                    branch_name="agent/issue-43",
                    worktree_path=str(wt),
                    worker_slot=0,
                    worker_pgid=None,
                )
                detail = {"state": "OPEN", "labels": [], "title": "worker lifecycle", "body": "b"}
                headless_env = {"GH_TOKEN": "secret-sentinel-token"}
                run_mock = MagicMock(return_value=MagicMock(stdout="abc1234567890", returncode=0))

                def fake_run_gh(args: list[str], cwd: Path | None = None, check: bool = True):
                    if "list" in args:
                        return MagicMock(stdout="[]", returncode=0)
                    if "view" in args:
                        return MagicMock(stdout='{"number": 7}', returncode=0)
                    return MagicMock(stdout="", returncode=0)

                buf = io.StringIO()
                with patch.object(worker, "load_config", return_value=cfg), \
                        patch.object(worker, "TaskStore", return_value=store), \
                        patch.object(worker, "build_headless_env", return_value=headless_env), \
                        patch.object(worker, "get_remote_branch_sha", return_value=""), \
                        patch.object(worker, "get_issue_detail", return_value=detail), \
                        patch.object(worker, "run_cmd", run_mock), \
                        patch.object(worker, "commit_working_tree_if_dirty"), \
                        patch.object(worker, "write_handoff"), \
                        patch.object(worker, "invoke_claude",
                                     return_value=("sid-1", "SUMMARY-TEXT", 0.02, 3)), \
                        patch.object(worker, "run_quality_and_escalation_gates",
                                     return_value=(0, "all good")), \
                        patch.object(worker, "safe_push_branch", return_value=(True, "")), \
                        patch.object(worker, "run_gh", side_effect=fake_run_gh), \
                        patch.object(worker, "set_issue_status_label"), \
                        patch.object(worker, "post_fsm_comment"), \
                        contextlib.redirect_stdout(buf):
                    worker.execute_worker("fix", 43, claimed["epoch"])

                out = buf.getvalue()
                self.assertTrue(out)
                self.assertIn("start action=fix issue=#43", out)
                self.assertIn("runner done session_id=sid-1", out)
                self.assertIn("SUMMARY-TEXT", out)
                self.assertIn("gate attempt=1 exit=0", out)
                self.assertIn("PR_OPENED issue=#43 pr=#7 sha=abc12345", out)
                self.assertNotIn("secret-sentinel-token", out)
            finally:
                store.close()


class PrepareWorktreeShellInitTests(unittest.TestCase):
    """run_cmd(shell=True) must execute worktree_init_cmd on POSIX and Windows."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.origin = self.root / "origin.git"
        self.seed = self.root / "seed"
        self.repo = self.root / "repo"

        def git(*args: str, cwd: Path | None = None) -> None:
            subprocess.run(
                ["git", *args],
                cwd=cwd,
                check=True,
                capture_output=True,
                text=True,
            )

        git("init", "--bare", "-b", "main", str(self.origin))
        git("clone", str(self.origin), str(self.seed))
        git(
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--allow-empty",
            "-m",
            "init",
            cwd=self.seed,
        )
        git("push", "origin", "main", cwd=self.seed)
        git("clone", str(self.origin), str(self.repo))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_prepare_fresh_worktree_runs_shell_init_command(self) -> None:
        cfg = load_config(self.repo, env={})
        object.__setattr__(cfg, "worktree_root", self.root / "wts")
        cfg.ensure_dirs()

        marker = self.root / "init-ran.txt"
        script = self.root / "init_marker.py"
        script.write_text(
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('ok', encoding='utf-8')\n",
            encoding="utf-8",
        )
        object.__setattr__(cfg, "worktree_init_cmd", f'"{sys.executable}" "{script}"')

        store = TaskStore(cfg.db_path)
        try:
            claimed = store.try_claim_issue(7, self.root / "wts", [], 60)
            assert claimed is not None
            wt = self.root / "wt7"
            slot = daemon.prepare_fresh_worktree(cfg, store, 7, wt, "agent/issue-7")
            self.assertEqual(slot, 0)
            self.assertTrue(wt.exists())
            self.assertEqual(marker.read_text(encoding="utf-8"), "ok")
        finally:
            store.close()


class StaleClaimedLeaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = load_config(self.root, env={})
        self.cfg.ensure_dirs()
        self.store = TaskStore(self.cfg.db_path)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _claim_dead_worker(self, issue: int = 7) -> int:
        self.assertIsNotNone(self.store.try_claim_issue(issue, self.root / "wts", [], 5400))
        self.store.update_fields(
            issue,
            status="CLAIMED",
            worker_pgid=424242,
            claimed_at=int(time.time()) - 120,
        )
        return issue

    def test_dead_worker_lease_is_released_and_relabelled(self) -> None:
        issue = self._claim_dead_worker()
        detail = {"state": "OPEN", "labels": [], "assignees": [], "title": "stale", "body": ""}
        with patch.object(daemon, "get_issue_detail", return_value=detail), patch.object(
            daemon, "is_pgid_alive", return_value=False
        ), patch.object(daemon, "set_issue_status_label") as relabel:
            daemon.scan_active_leases(self.cfg, self.store)
        row = self.store.conn.execute(
            "SELECT status, worker_pgid FROM issue_tasks WHERE issue_number = ?", (issue,)
        ).fetchone()
        self.assertEqual(row["status"], "RELEASED")
        self.assertIsNone(row["worker_pgid"])
        relabel.assert_called_once_with(self.cfg.repo_root, issue, "status:claim-ready")

    def test_alive_worker_lease_is_kept(self) -> None:
        issue = self._claim_dead_worker()
        detail = {"state": "OPEN", "labels": [], "assignees": [], "title": "alive", "body": ""}
        with patch.object(daemon, "get_issue_detail", return_value=detail), patch.object(
            daemon, "is_pgid_alive", return_value=True
        ), patch.object(daemon, "set_issue_status_label"):
            daemon.scan_active_leases(self.cfg, self.store)
        row = self.store.conn.execute(
            "SELECT status FROM issue_tasks WHERE issue_number = ?", (issue,)
        ).fetchone()
        self.assertEqual(row["status"], "CLAIMED")


class CiLatestRunTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = load_config(self.root, env={})
        self.cfg.ensure_dirs()
        self.store = TaskStore(self.cfg.db_path)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_older_failure_ignored_when_latest_run_is_green(self) -> None:
        latest = [
            {
                "databaseId": 901,
                "workflowName": "CI",
                "conclusion": "success",
                "headSha": "a" * 40,
                "url": "https://example.invalid/run/901",
                "createdAt": "2026-12-11T06:00:00Z",
            },
            {
                "databaseId": 900,
                "workflowName": "CI",
                "conclusion": "failure",
                "headSha": "b" * 40,
                "url": "https://example.invalid/run/900",
                "createdAt": "2026-12-11T05:00:00Z",
            },
        ]
        with patch.object(daemon, "list_latest_base_runs", return_value=latest), patch.object(
            daemon, "fetch_failed_run_tail"
        ) as tail, patch.object(daemon, "run_gh") as gh:
            daemon.scan_main_ci_failures(self.cfg, self.store)
        tail.assert_not_called()
        gh.assert_not_called()
        count = self.store.conn.execute("SELECT COUNT(*) AS c FROM ci_incidents").fetchone()["c"]
        self.assertEqual(count, 0)


class DeletedIssueHandlingTests(unittest.TestCase):
    """Deleted tracked issues must not crash a tick; stale rows are marked CLOSED."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = load_config(self.root, env={})
        self.cfg.ensure_dirs()
        self.store = TaskStore(self.cfg.db_path)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    @staticmethod
    def _missing_detail(issue: int) -> dict:
        return {
            "number": issue,
            "state": "CLOSED",
            "title": "",
            "body": "",
            "labels": [],
            "assignees": [],
            "comments": [],
            "updatedAt": None,
            "missing": True,
        }

    def _claimed_task(self, issue: int, pgid: int = 424242) -> Path:
        claimed = self.store.try_claim_issue(issue, self.root / "wts", [], 5400)
        assert claimed is not None
        wt = self.root / f"wt{issue}"
        wt.mkdir()
        self.store.update_fields(
            issue,
            status="CLAIMED",
            worktree_path=str(wt),
            worker_pgid=pgid,
        )
        return wt

    def test_scan_active_leases_closes_deleted_issue(self) -> None:
        issue = 61
        self._claimed_task(issue)
        with patch.object(
            daemon, "get_issue_detail", return_value=self._missing_detail(issue)
        ), patch.object(daemon, "kill_worker_pgid") as kill, patch.object(
            daemon, "cleanup_worktree"
        ) as cleanup:
            daemon.scan_active_leases(self.cfg, self.store)

        row = self.store.conn.execute(
            "SELECT status, worker_pgid FROM issue_tasks WHERE issue_number = ?", (issue,)
        ).fetchone()
        self.assertEqual(row["status"], "CLOSED")
        self.assertIsNone(row["worker_pgid"])
        kill.assert_called_once_with(424242)
        cleanup.assert_called_once()

    def test_scan_active_leases_skips_transient_failure(self) -> None:
        issue = 62
        self._claimed_task(issue)
        unavailable = {
            "number": issue,
            "state": "UNKNOWN",
            "labels": [],
            "assignees": [],
            "comments": [],
            "missing": False,
        }
        with patch.object(daemon, "get_issue_detail", return_value=unavailable), \
                patch.object(daemon, "kill_worker_pgid") as kill, \
                patch.object(daemon, "cleanup_worktree") as cleanup, \
                patch.object(daemon, "is_pgid_alive", return_value=False):
            daemon.scan_active_leases(self.cfg, self.store)

        row = self.store.conn.execute(
            "SELECT status, worker_pgid FROM issue_tasks WHERE issue_number = ?", (issue,)
        ).fetchone()
        self.assertEqual(row["status"], "CLAIMED")
        self.assertEqual(row["worker_pgid"], 424242)
        kill.assert_not_called()
        cleanup.assert_not_called()

    def test_run_tick_survives_deleted_issue_and_cleans_row(self) -> None:
        issue = 63
        self._claimed_task(issue)
        with patch.object(
            daemon, "get_issue_detail", return_value=self._missing_detail(issue)
        ), patch.object(daemon, "scan_main_ci_failures"), patch.object(
            daemon, "scan_needs_decision"
        ), patch.object(daemon, "scan_open_prs"), patch.object(
            daemon, "scan_claimable_issues"
        ), patch.object(daemon, "scan_housekeeping"), patch.object(
            daemon, "kill_worker_pgid"
        ), patch.object(daemon, "cleanup_worktree"):
            daemon.run_tick(self.cfg, self.store)

        row = self.store.conn.execute(
            "SELECT status, worker_pgid FROM issue_tasks WHERE issue_number = ?", (issue,)
        ).fetchone()
        self.assertEqual(row["status"], "CLOSED")
        self.assertIsNone(row["worker_pgid"])


class CostBudgetTests(unittest.TestCase):
    def test_existing_db_migration_adds_cost_columns(self) -> None:
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "state.db"
            conn = sqlite3.connect(db)
            conn.executescript(
                """
                CREATE TABLE issue_tasks (
                    issue_number INTEGER PRIMARY KEY, status TEXT NOT NULL,
                    epoch INTEGER NOT NULL DEFAULT 1, worker_pgid INTEGER,
                    session_id TEXT, worktree_path TEXT NOT NULL,
                    branch_name TEXT NOT NULL, pr_number INTEGER,
                    last_handled_sha TEXT, green_notified_sha TEXT,
                    fix_rounds INTEGER NOT NULL DEFAULT 0,
                    allow_flags TEXT NOT NULL DEFAULT '[]',
                    claimed_at INTEGER NOT NULL, warned_at INTEGER,
                    needs_decision_at INTEGER, lease_until INTEGER NOT NULL,
                    takeover_at INTEGER, updated_at INTEGER NOT NULL
                );
                INSERT INTO issue_tasks VALUES
                    (7, 'CLOSED', 1, NULL, NULL, '/tmp/wt', 'agent/issue-7', NULL,
                     NULL, NULL, 0, '[]', 1000, NULL, NULL, 2000, NULL, 1000);
                """
            )
            conn.commit()
            conn.close()

            store = TaskStore(db)
            try:
                cols = {r[1] for r in store.conn.execute("PRAGMA table_info(issue_tasks)")}
                self.assertIn("total_cost_usd", cols)
                self.assertIn("total_turns", cols)
                store.add_task_usage(7, 0.5, 4)
                store.add_task_usage(7, 0.25, 2)
                task = store.get_task(7)
                assert task is not None
                self.assertAlmostEqual(task["total_cost_usd"], 0.75)
                self.assertEqual(task["total_turns"], 6)
                self.assertAlmostEqual(store.sum_issue_cost(7), 0.75)
                self.assertAlmostEqual(store.sum_daily_cost(int(time.time()) - 60), 0.75)
                self.assertEqual(store.sum_daily_cost(int(time.time()) + 60), 0.0)
                self.assertEqual(task["status"], "CLOSED")
            finally:
                store.close()

    def test_per_issue_budget_escalates_with_exit_42(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = load_config(root, env={})
            cfg.max_cost_per_issue_usd = 1.0
            cfg.ensure_dirs()
            store = TaskStore(cfg.db_path)
            try:
                claimed = store.try_claim_issue(71, root / "wts", [], 600)
                assert claimed is not None
                with patch.object(
                    worker, "run_quality_and_escalation_gates", return_value=(1, "tests failed")
                ), patch.object(
                    worker, "invoke_claude", return_value=("sid", "still failing", 2.5, 9)
                ):
                    code, output, _, _ = worker.run_gate_with_retries(
                        cfg, store, 71, claimed["epoch"], root, [], None, headless_env={}
                    )
                self.assertEqual(code, 42)
                self.assertIn("COST_BUDGET", output)
                self.assertAlmostEqual(store.sum_issue_cost(71), 2.5)
            finally:
                store.close()

    def test_daily_budget_skips_new_claims(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = load_config(root, env={})
            cfg.max_daily_cost_usd = 1.0
            cfg.ensure_dirs()
            store = TaskStore(cfg.db_path)
            try:
                claimed = store.try_claim_issue(81, root / "wts", [], 600)
                assert claimed is not None
                store.add_task_usage(81, 1.5, 5)
                with patch.object(daemon, "list_claim_ready_issues") as list_issues:
                    daemon.scan_claimable_issues(cfg, store)
                list_issues.assert_not_called()
            finally:
                store.close()


class PrFixObservabilityAndSafetyTests(unittest.TestCase):
    """Regression coverage for PR fix observability and safety guards."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = load_config(self.root, env={})
        self.cfg.ensure_dirs()
        self.store = TaskStore(self.cfg.db_path)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _pr_task(self, issue_num: int, worktree: Path, pr_number: int) -> None:
        claimed = self.store.try_claim_issue(issue_num, self.root / "wts", [], 5400)
        assert claimed is not None
        worktree.mkdir(parents=True, exist_ok=True)
        self.store.update_fields(
            issue_num,
            status="PR_OPENED",
            pr_number=pr_number,
            worktree_path=str(worktree),
            branch_name=f"agent/issue-{issue_num}",
            worker_pgid=None,
        )

    def test_resume_pr_posts_started_comment_with_round_and_reasons(self) -> None:
        wt = self.root / "wt101"
        self._pr_task(101, wt, 501)
        pr_info = _open_pr_info("deadbeef", failed=True)
        pr_info["actionable_feedback"] = ["File `a.py:1`: unresolved"]
        comments: list[tuple[str, dict]] = []
        with patch.object(
            daemon, "get_issue_detail", return_value={"state": "OPEN", "assignees": [], "labels": []}
        ), patch.object(daemon, "pause_for_human_takeover", return_value=False), patch.object(
            daemon, "inspect_pr_status", return_value=pr_info
        ), patch.object(
            daemon,
            "fetch_failed_check_logs",
            return_value=FailedCheckLogs(ok=True, markdown="FAIL LOG"),
        ), patch.object(
            daemon, "spawn_worker"
        ) as spawn, patch.object(daemon, "set_issue_status_label"), patch.object(
            daemon, "run_gh"
        ), patch.object(
            daemon,
            "post_fsm_comment",
            side_effect=lambda *a, **k: comments.append((a[2], a[3])),
        ):
            daemon.scan_open_prs(self.cfg, self.store)
        spawn.assert_called_once()
        self.assertEqual(spawn.call_args.kwargs["action"], "resume_pr")
        started = [(body, meta) for body, meta in comments if meta.get("event") == "pr_fix_started"]
        self.assertEqual(len(started), 1)
        body, meta = started[0]
        self.assertIn("第 1/3 轮自动修复", body)
        self.assertIn("`ci`", body)
        self.assertIn("未解决评审意见 1 条", body)
        self.assertEqual(meta["round"], 1)

    def test_cancelled_check_run_is_not_treated_as_failure(self) -> None:
        payload = {
            "state": "OPEN",
            "isDraft": True,
            "headRefOid": "abc123",
            "url": "https://example.invalid/pr/7",
            "commits": {
                "nodes": [
                    {
                        "commit": {
                            "oid": "abc123",
                            "pushedDate": "2026-01-01T00:00:00Z",
                            "committedDate": "2026-01-01T00:00:00Z",
                            "statusCheckRollup": {
                                "state": "FAILURE",
                                "contexts": {
                                    "nodes": [
                                        {
                                            "__typename": "CheckRun",
                                            "name": "ci-cancelled",
                                            "status": "COMPLETED",
                                            "conclusion": "CANCELLED",
                                            "detailsUrl": "https://example.invalid/run/1",
                                        },
                                        {
                                            "__typename": "CheckRun",
                                            "name": "lint",
                                            "status": "COMPLETED",
                                            "conclusion": "FAILURE",
                                            "detailsUrl": "https://example.invalid/run/2",
                                        },
                                    ]
                                },
                            },
                        }
                    }
                ]
            },
            "reviews": {"nodes": []},
            "reviewThreads": {"nodes": []},
        }
        graphql = json.dumps({"data": {"repository": {"pullRequest": payload}}})
        with patch("claimd.gh_client.get_repo_owner_name", return_value=("o", "r")), patch(
            "claimd.gh_client.run_gh", return_value=MagicMock(stdout=graphql)
        ):
            info = daemon.inspect_pr_status(self.cfg.repo_root, 7, [], [])
        names = [check["name"] for check in info["failed_checks"]]
        self.assertEqual(names, ["lint"])

    def test_dead_resume_pr_worker_escalates_instead_of_sticking(self) -> None:
        wt = self.root / "wt102"
        self._pr_task(102, wt, 502)
        self.store.update_fields(102, worker_pgid=888888, last_handled_sha="deadbeef")
        comments: list[tuple[str, dict]] = []
        with patch.object(
            daemon, "get_issue_detail", return_value={"state": "OPEN", "assignees": [], "labels": []}
        ), patch.object(daemon, "is_pgid_alive", return_value=False), patch.object(
            daemon, "pause_for_human_takeover", return_value=False
        ), patch.object(daemon, "inspect_pr_status") as inspect, patch.object(
            daemon, "set_issue_status_label"
        ), patch.object(
            daemon,
            "post_fsm_comment",
            side_effect=lambda *a, **k: comments.append((a[2], a[3])),
        ):
            daemon.scan_open_prs(self.cfg, self.store)
        inspect.assert_not_called()
        task = self.store.get_task(102)
        assert task is not None
        self.assertEqual(task["status"], "NEEDS_DECISION")
        self.assertIsNone(task["worker_pgid"])
        self.assertTrue(any(meta.get("event") == "resume_pr_crashed" for _, meta in comments))

    def test_resume_pr_without_new_commit_escalates_to_needs_decision(self) -> None:
        wt = self.root / "wt103"
        claimed = self.store.try_claim_issue(103, self.root / "wts", [], 5400)
        assert claimed is not None
        wt.mkdir()
        self.store.update_fields(
            103,
            status="PR_OPENED",
            pr_number=503,
            worktree_path=str(wt),
            branch_name="agent/issue-103",
            worker_pgid=None,
        )
        detail = {"state": "OPEN", "labels": [], "title": "x", "body": "y"}
        run_result = MagicMock(stdout="abc1234567890", returncode=0)
        comments: list[str] = []
        with patch.object(worker, "load_config", return_value=self.cfg), patch.object(
            worker, "TaskStore", return_value=self.store
        ), patch.object(
            worker, "get_remote_branch_sha", return_value="abc1234567890"
        ), patch.object(worker, "build_headless_env", return_value={}), patch.object(
            worker, "get_issue_detail", return_value=detail
        ), patch.object(
            worker, "sync_remote_human_commits", return_value=(True, "", "")
        ), patch.object(
            worker, "invoke_claude", return_value=("sid", "nothing to change", 0.0, 1)
        ), patch.object(worker, "commit_working_tree_if_dirty"), patch.object(
            worker, "write_handoff"
        ), patch.object(
            worker, "run_gate_with_retries", return_value=(0, "ok", None, "")
        ), patch.object(
            worker, "safe_push_branch", return_value=(True, "")
        ), patch.object(
            worker, "run_cmd", return_value=run_result
        ), patch.object(
            worker, "set_issue_status_label"
        ), patch.object(
            worker, "post_fsm_comment", side_effect=lambda *a, **k: comments.append(a[2])
        ):
            worker.execute_worker("resume_pr", 103, claimed["epoch"])
        task = self.store.get_task(103)
        assert task is not None
        self.assertEqual(task["status"], "NEEDS_DECISION")
        self.assertIsNone(task["worker_pgid"])
        self.assertTrue(any("AUTO_FIX_NO_COMMIT" in body for body in comments))

    def test_daily_budget_blocks_resume_pr_and_decision(self) -> None:
        self.cfg.max_daily_cost_usd = 1.0
        wt = self.root / "wt104"
        self._pr_task(104, wt, 504)
        wt2 = self.root / "wt105"
        wt2.mkdir()
        claimed = self.store.try_claim_issue(105, self.root / "wts", [], 5400)
        assert claimed is not None
        self.store.update_fields(
            105,
            status="NEEDS_DECISION",
            worktree_path=str(wt2),
            branch_name="agent/issue-105",
            worker_pgid=None,
            fix_rounds=0,
        )
        self.store.add_task_usage(105, 1.5, 3)
        pr_info = _open_pr_info("deadbeef", failed=True)
        with patch.object(
            daemon, "get_issue_detail", return_value={"state": "OPEN", "assignees": [], "labels": []}
        ), patch.object(daemon, "pause_for_human_takeover", return_value=False), patch.object(
            daemon, "inspect_pr_status", return_value=pr_info
        ), patch.object(
            daemon,
            "fetch_failed_check_logs",
            return_value=FailedCheckLogs(ok=True, markdown="LOG"),
        ), patch.object(
            daemon, "spawn_worker"
        ) as spawn_pr, patch.object(daemon, "set_issue_status_label"), patch.object(
            daemon, "post_fsm_comment"
        ):
            daemon.scan_open_prs(self.cfg, self.store)
        spawn_pr.assert_not_called()
        task = self.store.get_task(104)
        assert task is not None
        self.assertEqual(task["fix_rounds"], 0)
        self.assertFalse((wt / ".claimd-feedback.md").exists())
        with patch.object(
            daemon, "get_issue_detail", return_value={"state": "OPEN", "assignees": [], "labels": []}
        ), patch.object(daemon, "has_human_assignee", return_value=False), patch.object(
            daemon, "spawn_worker"
        ) as spawn_dec, patch.object(daemon, "set_issue_status_label"), patch.object(
            daemon, "post_fsm_comment"
        ):
            daemon.scan_needs_decision(self.cfg, self.store)
        spawn_dec.assert_not_called()
        task = self.store.get_task(105)
        assert task is not None
        self.assertEqual(task["status"], "NEEDS_DECISION")

    def test_unavailable_failed_run_log_marks_result_unavailable(self) -> None:
        failed = [{"name": "ci", "url": "https://github.com/o/r/actions/runs/123/job/456"}]
        with patch(
            "claimd.gh_client.fetch_failed_run_tail",
            return_value=FailedRunLog(ok=False, error="TLS handshake timeout"),
        ) as fetch:
            result = daemon.fetch_failed_check_logs(self.cfg.repo_root, failed)
        fetch.assert_called_once()
        self.assertFalse(result.ok)
        self.assertEqual(result.markdown, "")
        self.assertIn("TLS handshake timeout", result.errors[0])
        self.assertNotIn("```", result.markdown)


class CiLogGuardAndDecisionRecoveryTests(unittest.TestCase):
    """Regression coverage for CI-log guards and green decision recovery."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = load_config(self.root, env={})
        self.cfg.ensure_dirs()
        self.store = TaskStore(self.cfg.db_path)
        daemon.reset_log_fetch_skip_streaks()

    def tearDown(self) -> None:
        daemon.reset_log_fetch_skip_streaks()
        self.store.close()
        self._tmp.cleanup()

    def _pr_task(self, issue_num: int, worktree: Path, pr_number: int) -> None:
        claimed = self.store.try_claim_issue(issue_num, self.root / "wts", [], 5400)
        assert claimed is not None
        worktree.mkdir(parents=True, exist_ok=True)
        self.store.update_fields(
            issue_num,
            status="PR_OPENED",
            pr_number=pr_number,
            worktree_path=str(worktree),
            branch_name=f"agent/issue-{issue_num}",
            worker_pgid=None,
        )

    def _decision_task(
        self, issue_num: int, worktree: Path, pr_number: int
    ) -> dict:
        claimed = self.store.try_claim_issue(issue_num, self.root / "wts", [], 5400)
        assert claimed is not None
        worktree.mkdir(parents=True, exist_ok=True)
        self.store.update_fields(
            issue_num,
            status="NEEDS_DECISION",
            pr_number=pr_number,
            worktree_path=str(worktree),
            branch_name=f"agent/issue-{issue_num}",
            worker_pgid=None,
            fix_rounds=2,
            last_handled_sha="old-sha",
            green_notified_sha=None,
        )
        task = self.store.get_task(issue_num)
        assert task is not None
        return task

    def test_log_fetch_failure_skips_round_then_recovers(self) -> None:
        wt = self.root / "wt106"
        self._pr_task(106, wt, 506)
        pr_info = _open_pr_info("abc123def", failed=True)
        pr_info["actionable_feedback"] = ["File `a.py:1`: unresolved"]
        comments: list[tuple[str, dict]] = []
        errors = ("check `ci` (run 123): net/http: TLS handshake timeout",)
        with patch.object(
            daemon,
            "get_issue_detail",
            return_value={"state": "OPEN", "assignees": [], "labels": []},
        ), patch.object(
            daemon, "pause_for_human_takeover", return_value=False
        ), patch.object(
            daemon, "inspect_pr_status", return_value=pr_info
        ), patch.object(
            daemon,
            "fetch_failed_check_logs",
            side_effect=[
                FailedCheckLogs(ok=False, errors=errors),
                FailedCheckLogs(ok=False, errors=errors),
                FailedCheckLogs(ok=True, markdown="actual failure log"),
            ],
        ) as fetch, patch.object(daemon, "spawn_worker") as spawn, patch.object(
            daemon, "set_issue_status_label"
        ), patch.object(
            daemon,
            "post_fsm_comment",
            side_effect=lambda *a, **k: comments.append((a[2], a[3])),
        ):
            with self.assertLogs("claimd.l0", level="WARNING") as logs:
                daemon.scan_open_prs(self.cfg, self.store)
                daemon.scan_open_prs(self.cfg, self.store)

            spawn.assert_not_called()
            task = self.store.get_task(106)
            assert task is not None
            self.assertEqual(task["status"], "PR_OPENED")
            self.assertEqual(task["fix_rounds"], 0)
            self.assertIsNone(task["last_handled_sha"])
            self.assertFalse((wt / ".claimd-feedback.md").exists())
            self.assertEqual(comments, [])
            self.assertTrue(
                any("consecutive skipped ticks=1" in line for line in logs.output)
            )
            self.assertTrue(
                any("consecutive skipped ticks=2" in line for line in logs.output)
            )

            daemon.scan_open_prs(self.cfg, self.store)

        self.assertEqual(fetch.call_count, 3)
        spawn.assert_called_once()
        self.assertEqual(spawn.call_args.kwargs["action"], "resume_pr")
        task = self.store.get_task(106)
        assert task is not None
        self.assertEqual(task["fix_rounds"], 1)
        self.assertEqual(task["last_handled_sha"], "abc123def")
        feedback = (wt / ".claimd-feedback.md").read_text(encoding="utf-8")
        self.assertIn("actual failure log", feedback)
        self.assertIn("unresolved", feedback)
        self.assertNotIn("TLS handshake timeout", feedback)
        self.assertEqual(
            [meta.get("event") for _, meta in comments], ["pr_fix_started"]
        )
        self.assertEqual(daemon._log_fetch_skip_streaks, {})

    def test_main_ci_log_failure_skips_incident_creation(self) -> None:
        latest = [
            {
                "databaseId": 777,
                "workflowName": "CI",
                "conclusion": "failure",
                "headSha": "a" * 40,
                "url": "https://example.invalid/run/777",
                "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
        ]
        with patch.object(
            daemon, "list_latest_base_runs", return_value=latest
        ), patch.object(
            daemon,
            "fetch_failed_run_tail",
            return_value=FailedRunLog(ok=False, error="TLS handshake timeout"),
        ) as fetch, patch.object(daemon, "run_gh") as gh:
            with self.assertLogs("claimd.l0", level="WARNING") as logs:
                daemon.scan_main_ci_failures(self.cfg, self.store)
        fetch.assert_called_once()
        gh.assert_not_called()
        count = self.store.conn.execute(
            "SELECT COUNT(*) AS c FROM ci_incidents"
        ).fetchone()["c"]
        self.assertEqual(count, 0)
        self.assertTrue(
            any("failure logs unavailable" in line for line in logs.output)
        )
        self.assertTrue(
            any("skipping incident handling" in line for line in logs.output)
        )

    def test_decision_removed_green_pr_skips_ai_and_posts_ready(self) -> None:
        object.__setattr__(self.cfg, "maintainers", ["alice"])
        object.__setattr__(self.cfg, "bot_github_login", "claimd-bot")
        object.__setattr__(self.cfg, "mark_pr_ready_on_green", True)
        wt = self.root / "wt107"
        self._decision_task(107, wt, 588)
        detail = {"state": "OPEN", "assignees": [], "labels": []}
        pr_info = _open_pr_info("newgreen123")
        pr_info["is_draft"] = True
        comments: list[tuple[str, dict]] = []
        with patch.object(daemon, "get_issue_detail", return_value=detail), patch.object(
            daemon, "inspect_pr_status", return_value=pr_info
        ) as inspect, patch.object(daemon, "spawn_worker") as spawn, patch.object(
            daemon, "set_issue_status_label"
        ) as set_label, patch.object(
            daemon, "run_gh"
        ) as gh, patch.object(
            daemon, "request_pr_reviewers"
        ) as reviewers, patch.object(
            daemon,
            "post_fsm_comment",
            side_effect=lambda *a, **k: comments.append((a[2], a[3])),
        ):
            daemon.scan_needs_decision(self.cfg, self.store)
            task = self.store.get_task(107)
            assert task is not None
            self.assertEqual(task["status"], "PR_OPENED")
            self.assertEqual(task["fix_rounds"], 0)
            self.assertIsNone(task["last_handled_sha"])
            self.assertIsNone(task["green_notified_sha"])
            self.assertIsNone(task["worker_pgid"])
            spawn.assert_not_called()
            self.assertEqual(
                [meta.get("event") for _, meta in comments],
                ["decision_resumed_green"],
            )
            self.assertEqual(
                set_label.call_args.args[:3],
                (self.cfg.repo_root, 107, "status:pr-opened"),
            )

            daemon.scan_open_prs(self.cfg, self.store)

        spawn.assert_not_called()
        self.assertEqual(inspect.call_count, 2)
        task = self.store.get_task(107)
        assert task is not None
        self.assertEqual(task["status"], "PR_OPENED")
        self.assertEqual(task["fix_rounds"], 0)
        self.assertEqual(task["last_handled_sha"], "newgreen123")
        self.assertEqual(task["green_notified_sha"], "newgreen123")
        events = [meta.get("event") for _, meta in comments]
        self.assertEqual(
            events, ["decision_resumed_green", "ready_for_human_merge"]
        )
        reviewers.assert_called_once_with(
            self.cfg.repo_root, 588, ["alice"], "claimd-bot"
        )
        gh.assert_any_call(["pr", "ready", "588"], cwd=self.cfg.repo_root, check=False)
        self.assertTrue(wt.exists())

    def test_decision_removed_non_green_pr_keeps_resume_decision_path(self) -> None:
        wt = self.root / "wt108"
        self._decision_task(108, wt, 590)
        detail = {"state": "OPEN", "assignees": [], "labels": []}
        with patch.object(daemon, "get_issue_detail", return_value=detail), patch.object(
            daemon,
            "inspect_pr_status",
            return_value=_open_pr_info("redsha", failed=True),
        ), patch.object(daemon, "spawn_worker") as spawn, patch.object(
            daemon, "set_issue_status_label"
        ), patch.object(daemon, "post_fsm_comment"):
            daemon.scan_needs_decision(self.cfg, self.store)
        spawn.assert_called_once()
        self.assertEqual(spawn.call_args.kwargs["action"], "resume_decision")
        task = self.store.get_task(108)
        assert task is not None
        self.assertEqual(task["status"], "CLAIMED")
        self.assertEqual(task["fix_rounds"], 0)

    def test_decision_removed_keeps_waiting_when_pr_status_unavailable(self) -> None:
        wt = self.root / "wt109"
        self._decision_task(109, wt, 591)
        detail = {"state": "OPEN", "assignees": [], "labels": []}
        with patch.object(daemon, "get_issue_detail", return_value=detail), patch.object(
            daemon,
            "inspect_pr_status",
            side_effect=RuntimeError("TLS handshake timeout"),
        ), patch.object(daemon, "spawn_worker") as spawn, patch.object(
            daemon, "set_issue_status_label"
        ), patch.object(daemon, "post_fsm_comment"):
            with self.assertLogs("claimd.l0", level="WARNING") as logs:
                daemon.scan_needs_decision(self.cfg, self.store)
        spawn.assert_not_called()
        task = self.store.get_task(109)
        assert task is not None
        self.assertEqual(task["status"], "NEEDS_DECISION")
        self.assertEqual(task["fix_rounds"], 2)
        self.assertTrue(
            any("keeping NEEDS_DECISION for retry" in line for line in logs.output)
        )

    def test_decision_removed_green_pr_dry_run_does_not_write(self) -> None:
        wt = self.root / "wt110"
        self._decision_task(110, wt, 592)
        detail = {"state": "OPEN", "assignees": [], "labels": []}
        with patch.object(daemon, "get_issue_detail", return_value=detail), patch.object(
            daemon, "inspect_pr_status", return_value=_open_pr_info("greensha")
        ) as inspect, patch.object(daemon, "spawn_worker") as spawn, patch.object(
            daemon, "set_issue_status_label"
        ) as set_label, patch.object(daemon, "post_fsm_comment") as comment:
            daemon.scan_needs_decision(self.cfg, self.store, dry_run=True)
        inspect.assert_called_once()
        spawn.assert_not_called()
        set_label.assert_not_called()
        comment.assert_not_called()
        task = self.store.get_task(110)
        assert task is not None
        self.assertEqual(task["status"], "NEEDS_DECISION")
        self.assertEqual(task["fix_rounds"], 2)
        self.assertEqual(task["last_handled_sha"], "old-sha")


if __name__ == "__main__":
    unittest.main()
