from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import claimd.daemon as daemon
import claimd.gh_client as gh_client
from claimd.config import load_config
from claimd.db import TaskStore


class CiIncidentGenerationRemovalTests(unittest.TestCase):
    def test_generation_paths_are_removed(self) -> None:
        self.assertFalse(hasattr(daemon, "scan_main_ci_failures"))
        self.assertFalse(hasattr(daemon, "list_latest_base_runs"))
        self.assertFalse(hasattr(daemon, "count_open_ci_issues"))
        self.assertFalse(hasattr(gh_client, "list_failed_base_runs"))
        self.assertFalse(hasattr(gh_client, "list_latest_base_runs"))
        self.assertFalse(hasattr(gh_client, "count_open_ci_issues"))
        self.assertNotIn("ci-broken", gh_client.REQUIRED_LABELS)

    def test_new_database_has_no_ci_incidents_table(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp), env={})
            cfg.ensure_dirs()
            store = TaskStore(cfg.db_path)
            try:
                tables = {
                    row["name"]
                    for row in store.conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    )
                }
            finally:
                store.close()
        self.assertNotIn("ci_incidents", tables)

    def test_legacy_database_with_ci_incidents_still_opens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp), env={})
            cfg.ensure_dirs()
            conn = sqlite3.connect(cfg.db_path)
            conn.execute(
                "CREATE TABLE ci_incidents ("
                "fingerprint TEXT PRIMARY KEY, issue_number INTEGER NOT NULL, "
                "last_run_id INTEGER NOT NULL, created_at INTEGER NOT NULL)"
            )
            conn.commit()
            conn.close()
            store = TaskStore(cfg.db_path)
            try:
                row = store.conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'issue_tasks'"
                ).fetchone()
            finally:
                store.close()
        self.assertIsNotNone(row)


if __name__ == "__main__":
    unittest.main()
