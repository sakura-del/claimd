from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from claimd.db import TaskStore, connect_db, ensure_migrations, kill_worker_pgid


class DatabaseLeaseTests(unittest.TestCase):
    def test_atomic_claim_epoch_and_branch_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = TaskStore(root / "state.db")
            try:
                first = store.try_claim_issue(
                    7, root / "worktrees", ["allow:docs"], 5400, branch_prefix="bot/task-"
                )
                self.assertIsNotNone(first)
                assert first is not None
                self.assertEqual(first["epoch"], 1)
                self.assertEqual(first["branch_name"], "bot/task-7")
                self.assertIsNone(
                    store.try_claim_issue(7, root / "worktrees", [], 5400, branch_prefix="bot/task-")
                )
                self.assertTrue(store.verify_epoch(7, 1))
                self.assertFalse(store.verify_epoch(7, 2))
            finally:
                store.conn.close()

    def test_legacy_schema_is_migrated_without_losing_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(path)
            conn.execute(
                "CREATE TABLE issue_tasks (issue_number INTEGER PRIMARY KEY, status TEXT NOT NULL)"
            )
            conn.execute("INSERT INTO issue_tasks VALUES (9, 'CLOSED')")
            conn.commit()
            conn.close()
            migrated = connect_db(path)
            try:
                ensure_migrations(migrated)
                columns = {row[1] for row in migrated.execute("PRAGMA table_info(issue_tasks)")}
                self.assertIn("worker_slot", columns)
                self.assertEqual(migrated.execute("SELECT COUNT(*) FROM issue_tasks").fetchone()[0], 1)
                self.assertEqual(migrated.execute("SELECT issue_number FROM issue_tasks").fetchone()[0], 9)
            finally:
                migrated.close()

    def test_reclaim_resets_pr_and_sha_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = TaskStore(root / "state.db")
            try:
                self.assertIsNotNone(store.try_claim_issue(5, root / "worktrees", [], 60))
                store.update_fields(
                    5,
                    status="CLOSED",
                    worker_pgid=None,
                    pr_number=42,
                    last_handled_sha="deadbeef",
                    green_notified_sha="deadbeef",
                    worker_slot=1,
                )
                reclaimed = store.try_claim_issue(5, root / "worktrees", [], 60)
                assert reclaimed is not None
                self.assertEqual(reclaimed["epoch"], 2)
                self.assertIsNone(reclaimed["pr_number"])
                self.assertIsNone(reclaimed["last_handled_sha"])
                self.assertIsNone(reclaimed["green_notified_sha"])
                self.assertEqual(reclaimed["worker_slot"], 0)
                self.assertEqual(reclaimed["fix_rounds"], 0)
            finally:
                store.close()

    def test_failed_task_cannot_be_revived_by_stale_epoch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = TaskStore(root / "state.db")
            try:
                self.assertIsNotNone(store.try_claim_issue(6, root / "worktrees", [], 60))
                store.update_fields(6, status="FAILED", worker_pgid=None)
                self.assertFalse(store.verify_epoch(6, 1))
                self.assertFalse(store.verify_epoch(6, 2))
            finally:
                store.close()

    def test_slots_skip_only_live_worker_pids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = TaskStore(root / "state.db")
            try:
                task = store.try_claim_issue(1, root / "worktrees", [], 60)
                assert task is not None
                store.update_fields(1, worker_pgid=111, worker_slot=0)
                task2 = store.try_claim_issue(2, root / "worktrees", [], 60)
                assert task2 is not None
                store.update_fields(2, worker_pgid=222, worker_slot=1)
                with patch("claimd.db.is_pgid_alive", side_effect=lambda pgid: pgid == 222):
                    self.assertEqual(store.allocate_worker_slot(2), 0)
                with patch("claimd.db.is_pgid_alive", return_value=True):
                    self.assertEqual(store.allocate_worker_slot(2), 0)
            finally:
                store.conn.close()

    def test_windows_process_kill_fallback(self) -> None:
        with patch("claimd.db.is_pgid_alive", side_effect=[True, False]), \
                patch("claimd.db.os.killpg", None, create=True), \
                patch("claimd.db.os.kill", create=True) as mock_kill:
            kill_worker_pgid(123)
            mock_kill.assert_called_once()


if __name__ == "__main__":
    unittest.main()
