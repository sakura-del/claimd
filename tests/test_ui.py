from __future__ import annotations

import http.client
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from claimd import cli
from claimd.config import load_config
from claimd.db import TaskStore, connect_db, ensure_migrations
from claimd.multi import load_multi_config
from claimd.ui import DashboardState, create_ui_server


def _clean_claimd_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("CLAIMD_")}


def _start_server(state: DashboardState):
    server = create_ui_server(state, host="127.0.0.1", port=0)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return server, thread, port


def _stop_server(server, thread: threading.Thread) -> None:
    server.shutdown()
    thread.join(timeout=3.0)
    server.server_close()


def _http_request(
    port: int,
    method: str,
    path: str,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        headers = {"Content-Length": str(len(body))} if body is not None else {}
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data
    finally:
        conn.close()


def _read_sse_events(
    resp: http.client.HTTPResponse,
    target_data_count: int,
    *,
    timeout_sec: float = 5.0,
) -> list[tuple[str, str]]:
    """Read SSE frames until target_data_count default 'message' events arrive."""
    events: list[tuple[str, str]] = []
    event_name = "message"
    data_lines: list[str] = []
    deadline = time.monotonic() + timeout_sec
    data_count = 0

    while data_count < target_data_count and time.monotonic() < deadline:
        raw = resp.readline()
        if not raw:
            break
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if line == "":
            if data_lines:
                payload = "\n".join(data_lines)
                events.append((event_name, payload))
                if event_name == "message":
                    data_count += 1
            event_name = "message"
            data_lines = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event_name = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            val = line.split(":", 1)[1]
            if val.startswith(" "):
                val = val[1:]
            data_lines.append(val)
    return events


class TaskPhaseMigrationTests(unittest.TestCase):
    def test_idempotent_phase_migration_and_set_phase_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            # Build a legacy issue_tasks table lacking phase columns.
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE issue_tasks (
                    issue_number INTEGER PRIMARY KEY,
                    status TEXT NOT NULL,
                    epoch INTEGER NOT NULL DEFAULT 1,
                    worker_pgid INTEGER,
                    session_id TEXT,
                    worktree_path TEXT NOT NULL DEFAULT '',
                    branch_name TEXT NOT NULL DEFAULT '',
                    pr_number INTEGER,
                    last_handled_sha TEXT,
                    green_notified_sha TEXT,
                    fix_rounds INTEGER NOT NULL DEFAULT 0,
                    allow_flags TEXT NOT NULL DEFAULT '[]',
                    claimed_at INTEGER NOT NULL DEFAULT 0,
                    warned_at INTEGER,
                    needs_decision_at INTEGER,
                    lease_until INTEGER NOT NULL DEFAULT 0,
                    takeover_at INTEGER,
                    updated_at INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute("INSERT INTO issue_tasks (issue_number, status) VALUES (11, 'CLAIMED')")
            conn.commit()
            conn.close()

            migrated = connect_db(db_path)
            try:
                # Re-running ensure_migrations must stay idempotent.
                ensure_migrations(migrated)
                ensure_migrations(migrated)
                cols = {row[1] for row in migrated.execute("PRAGMA table_info(issue_tasks)")}
                self.assertTrue({"phase", "phase_detail", "phase_updated_at"}.issubset(cols))
            finally:
                migrated.close()

            store = TaskStore(db_path)
            try:
                before = store.get_task(11)
                assert before is not None
                self.assertEqual(before["phase"], "")
                self.assertEqual(before["phase_detail"], "")
                self.assertIsNone(before["phase_updated_at"])

                store.set_phase(11, "running_agent", "action=fix provider=antigravity")
                after = store.get_task(11)
                assert after is not None
                self.assertEqual(after["phase"], "running_agent")
                self.assertEqual(after["phase_detail"], "action=fix provider=antigravity")
                self.assertIsInstance(after["phase_updated_at"], int)
                self.assertGreater(after["phase_updated_at"], 0)
                self.assertGreaterEqual(after["updated_at"], after["phase_updated_at"])

                # Closing and reclaiming resets phase fields cleanly.
                store.update_fields(11, status="CLOSED")
                reclaimed = store.try_claim_issue(11, Path(tmp) / "wts", [], 600)
                assert reclaimed is not None
                self.assertEqual(reclaimed["phase"], "")
                self.assertEqual(reclaimed["phase_detail"], "")
                self.assertIsNone(reclaimed["phase_updated_at"])
            finally:
                store.close()

    def test_status_json_exposes_phase_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, _clean_claimd_env(), clear=True
        ):
            repo = Path(tmp) / "repo"
            repo.mkdir()
            cfg = load_config(repo, env={})
            cfg.ensure_dirs()
            store = TaskStore(cfg.db_path)
            try:
                store.try_claim_issue(25, cfg.worktree_root, [], 600)
                store.set_phase(25, "running_gate", "attempt 1/3")
            finally:
                store.close()

            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli.main(["-C", str(repo), "status", "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(buf.getvalue())
            task = payload["tasks"][0]
            self.assertEqual(task["phase"], "running_gate")
            self.assertEqual(task["phase_detail"], "attempt 1/3")
            self.assertIsInstance(task["phase_updated_at"], int)

    def test_worker_transitions_record_expected_phases(self) -> None:
        from claimd import worker

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            cfg = load_config(repo, env={})
            cfg.max_local_gate_retries = 1
            cfg.ensure_dirs()
            store = TaskStore(cfg.db_path)
            try:
                store.try_claim_issue(31, cfg.worktree_root, [], 600)
                observed: list[tuple[str, str]] = []
                real_set_phase = store.set_phase

                def spy_set_phase(issue_number: int, phase: str, detail: str = "") -> None:
                    observed.append((phase, detail))
                    real_set_phase(issue_number, phase, detail)

                with patch.object(store, "set_phase", side_effect=spy_set_phase), patch.object(
                    worker, "run_quality_and_escalation_gates", side_effect=[(1, "boom"), (0, "ok")]
                ), patch.object(
                    worker, "invoke_claude", return_value=("sid-1", "fixed", 0.01, 1)
                ), patch.object(worker, "commit_working_tree_if_dirty"):
                    code, _, _, _ = worker.run_gate_with_retries(
                        cfg, store, 31, 1, repo, [], None
                    )
                self.assertEqual(code, 0)
                self.assertEqual(observed[0], ("running_gate", "attempt 1/2"))
                self.assertEqual(observed[1][0], "running_agent")
                self.assertEqual(observed[2], ("running_gate", "attempt 2/2"))

                with patch.object(worker, "set_issue_status_label"), patch.object(
                    worker, "post_fsm_comment"
                ):
                    worker.transition_needs_decision(
                        cfg, store, 31, 1, repo, "agent/issue-31", "NEEDS_DECISION: need review", skip_push=True
                    )
                t = store.get_task(31)
                assert t is not None
                self.assertEqual(t["phase"], "needs_decision")
                self.assertIn("need review", t["phase_detail"])

                store.try_claim_issue(32, cfg.worktree_root, [], 600)
                with patch.object(worker, "cleanup_worktree"), patch.object(
                    worker, "set_issue_status_label"
                ), patch.object(worker, "post_fsm_comment"):
                    worker.transition_failed(cfg, store, 32, 1, repo, "gate failed")
                t2 = store.get_task(32)
                assert t2 is not None
                self.assertEqual(t2["phase"], "failed")
                self.assertEqual(t2["phase_detail"], "gate failed")
            finally:
                store.close()


class DashboardHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self._env_patch = patch.dict(os.environ, _clean_claimd_env(), clear=True)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    def test_root_html_and_strict_read_only_methods(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            state = DashboardState.from_single_repo(repo, poll_interval=0.05)
            server, thread, port = _start_server(state)
            try:
                status, headers, body = _http_request(port, "GET", "/")
                self.assertEqual(status, 200)
                self.assertIn("text/html", headers.get("content-type", ""))
                html = body.decode("utf-8")
                self.assertIn("<!DOCTYPE html>", html)
                self.assertIn("/api/snapshot", html)
                self.assertIn("/api/logs/stream", html)
                # Must stay completely offline with no external script/stylesheet links.
                self.assertNotIn("https://cdn", html)
                self.assertNotIn("http://cdn", html)

                for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
                    code, resp_headers, _ = _http_request(port, method, "/api/snapshot", body=b"{}")
                    self.assertEqual(code, 405, f"{method} must be rejected with 405")
                    self.assertEqual(resp_headers.get("allow"), "GET")

                code_404, _, _ = _http_request(port, "GET", "/nonexistent")
                self.assertEqual(code_404, 404)
            finally:
                _stop_server(server, thread)

    def test_snapshot_single_repo_and_multi_repo_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_a = root / "repo-a"
            repo_b = root / "repo-b"
            repo_a.mkdir()
            repo_b.mkdir()
            (repo_a / ".claimd.toml").write_text(
                '[daemon]\nmax_workers = 2\nlog_file = ".claimd/logs/daemon.log"\n'
                '[runner]\nprovider = "antigravity"\n',
                encoding="utf-8",
            )
            (repo_b / ".claimd.toml").write_text(
                '[daemon]\nmax_workers = 1\n[runner]\nprovider = "claude"\n',
                encoding="utf-8",
            )

            cfg_a = load_config(repo_a, env={})
            cfg_a.ensure_dirs()
            store_a = TaskStore(cfg_a.db_path)
            try:
                store_a.try_claim_issue(10, cfg_a.worktree_root, [], 600)
                store_a.update_fields(
                    10,
                    status="CLAIMED",
                    worker_pgid=4242,
                    session_provider="antigravity",
                )
                store_a.set_phase(10, "running_agent", "action=fix provider=antigravity")
                store_a.add_task_usage(10, 0.25, 4)

                store_a.try_claim_issue(11, cfg_a.worktree_root, [], 600)
                store_a.update_fields(11, status="NEEDS_DECISION", pr_number=77)
                store_a.set_phase(11, "needs_decision", "protected path")

                store_a.record_pr_triage(77, "abc1234567", "MERGE_READY", [], 0.05, 2)
            finally:
                store_a.close()

            cfg_b = load_config(repo_b, env={})
            cfg_b.ensure_dirs()
            store_b = TaskStore(cfg_b.db_path)
            try:
                store_b.try_claim_issue(20, cfg_b.worktree_root, [], 600)
                store_b.update_fields(20, status="FAILED")
                store_b.set_phase(20, "failed", "gate retries exhausted")
                store_b.add_task_usage(20, 0.15, 3)
            finally:
                store_b.close()

            # 1) Single-repo snapshot
            single_state = DashboardState.from_single_repo(repo_a, poll_interval=0.05)
            server, thread, port = _start_server(single_state)
            try:
                with patch("claimd.ui.is_pgid_alive", side_effect=lambda pgid: pgid == 4242):
                    status, _, body = _http_request(port, "GET", "/api/snapshot")
                self.assertEqual(status, 200)
                snap = json.loads(body.decode("utf-8"))
                self.assertEqual(snap["mode"], "single")
                self.assertEqual(len(snap["repos"]), 1)
                self.assertEqual(snap["totals"]["active_workers"], 1)
                self.assertEqual(snap["totals"]["needs_decision"], 1)
                self.assertEqual(snap["totals"]["failed"], 0)
                self.assertAlmostEqual(snap["totals"]["daily_cost_usd"], 0.25, places=4)

                r0 = snap["repos"][0]
                self.assertEqual(r0["daemon"]["runner"], "antigravity")
                self.assertEqual(len(r0["tasks"]), 2)
                # Active worker task is sorted first.
                t0 = r0["tasks"][0]
                self.assertEqual(t0["issue_number"], 10)
                self.assertEqual(t0["phase"], "running_agent")
                self.assertEqual(t0["phase_detail"], "action=fix provider=antigravity")
                self.assertIsInstance(t0["phase_updated_at"], int)
                self.assertEqual(t0["session_provider"], "antigravity")
                self.assertAlmostEqual(t0["total_cost_usd"], 0.25, places=4)
                self.assertEqual(t0["total_turns"], 4)

                self.assertEqual(len(r0["pr_triages"]), 1)
                self.assertEqual(r0["pr_triages"][0]["pr_number"], 77)
                self.assertEqual(r0["pr_triages"][0]["verdict"], "MERGE_READY")
            finally:
                _stop_server(server, thread)

            # 2) Multi-repo snapshot
            manifest = root / "repos.toml"
            manifest.write_text(
                "max_total_workers = 4\n\n"
                "[[repos]]\n"
                f'path = "{repo_a.as_posix()}"\n\n'
                "[[repos]]\n"
                f'path = "{repo_b.as_posix()}"\n',
                encoding="utf-8",
            )
            multi = load_multi_config(manifest, env={})
            multi_state = DashboardState.from_multi_config(multi, poll_interval=0.05)
            server, thread, port = _start_server(multi_state)
            try:
                with patch("claimd.ui.is_pgid_alive", side_effect=lambda pgid: pgid == 4242):
                    status, _, body = _http_request(port, "GET", "/api/snapshot")
                self.assertEqual(status, 200)
                snap = json.loads(body.decode("utf-8"))
                self.assertEqual(snap["mode"], "multi")
                self.assertEqual(snap["max_total_workers"], 4)
                self.assertEqual(len(snap["repos"]), 2)
                self.assertEqual(snap["totals"]["active_workers"], 1)
                self.assertEqual(snap["totals"]["needs_decision"], 1)
                self.assertEqual(snap["totals"]["failed"], 1)
                self.assertAlmostEqual(snap["totals"]["daily_cost_usd"], 0.40, places=4)
            finally:
                _stop_server(server, thread)

    def test_log_stream_validation_rejects_bad_repo_and_params(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            state = DashboardState.from_single_repo(repo, poll_interval=0.05)
            server, thread, port = _start_server(state)
            try:
                for bad in ("abc", "../etc/passwd", "1.5", ""):
                    code, _, _ = _http_request(port, "GET", f"/api/logs/stream?repo={bad}")
                    self.assertEqual(code, 400, f"expected 400 for repo={bad!r}")

                for oor in ("-1", "1", "99"):
                    code, _, _ = _http_request(port, "GET", f"/api/logs/stream?repo={oor}")
                    self.assertEqual(code, 404, f"expected 404 for repo={oor!r}")

                code, _, _ = _http_request(port, "GET", "/api/logs/stream?repo=0&issue=notanint")
                self.assertEqual(code, 400)

                code, _, _ = _http_request(port, "GET", "/api/logs/stream?repo=0&tail=-5")
                self.assertEqual(code, 400)
            finally:
                _stop_server(server, thread)

    def test_log_stream_sse_tail_append_and_epoch_switch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            (repo / ".claimd.toml").write_text(
                '[daemon]\nlog_file = ".claimd/logs/daemon.log"\n',
                encoding="utf-8",
            )
            cfg = load_config(repo, env={})
            cfg.ensure_dirs()
            assert cfg.log_file is not None
            cfg.log_file.write_text("d-line-1\nd-line-2\nd-line-3\n", encoding="utf-8")

            worker_log_e1 = cfg.logs_dir / "issue-42-e1-fix.log"
            worker_log_e1.write_text("w-e1-1\nw-e1-2\n", encoding="utf-8")

            state = DashboardState.from_single_repo(repo, poll_interval=0.05)
            server, thread, port = _start_server(state)
            try:
                # 1) Stream daemon log: initial tail=2 + live appended line + truncation/rotation.
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
                try:
                    conn.request("GET", "/api/logs/stream?repo=0&tail=2")
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 200)
                    self.assertIn("text/event-stream", resp.getheader("Content-Type", ""))

                    initial = _read_sse_events(resp, target_data_count=2)
                    msg_lines = [data for ev, data in initial if ev == "message"]
                    self.assertEqual(msg_lines, ["d-line-2", "d-line-3"])

                    with cfg.log_file.open("a", encoding="utf-8", newline="\n") as fh:
                        fh.write("d-line-4-live\n")
                        fh.flush()

                    appended = _read_sse_events(resp, target_data_count=1)
                    self.assertEqual(
                        [data for ev, data in appended if ev == "message"],
                        ["d-line-4-live"],
                    )

                    # Simulate rotation/truncation (smaller new file).
                    cfg.log_file.write_text("d-rot-1\n", encoding="utf-8")
                    rotated = _read_sse_events(resp, target_data_count=1)
                    self.assertEqual(
                        [data for ev, data in rotated if ev == "message"],
                        ["d-rot-1"],
                    )
                finally:
                    conn.close()

                # 2) Stream worker log for issue #42 + switch to newer epoch log.
                conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
                try:
                    conn2.request("GET", "/api/logs/stream?repo=0&issue=42&tail=10")
                    resp2 = conn2.getresponse()
                    self.assertEqual(resp2.status, 200)

                    initial2 = _read_sse_events(resp2, target_data_count=2)
                    self.assertEqual(
                        [data for ev, data in initial2 if ev == "message"],
                        ["w-e1-1", "w-e1-2"],
                    )

                    worker_log_e2 = cfg.logs_dir / "issue-42-e2-fix.log"
                    worker_log_e2.write_text("w-e2-start\n", encoding="utf-8")
                    future = time.time() + 10
                    os.utime(worker_log_e2, (future, future))

                    switched = _read_sse_events(resp2, target_data_count=1)
                    self.assertEqual(
                        [data for ev, data in switched if ev == "message"],
                        ["w-e2-start"],
                    )
                    switch_events = [ev for ev, _ in switched if ev == "switch"]
                    self.assertTrue(switch_events, "expected SSE switch event on new epoch log")
                finally:
                    conn2.close()
            finally:
                _stop_server(server, thread)

    def test_snapshot_missing_db_stays_readonly_and_unconfigured_log_ends_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "fresh-repo"
            repo.mkdir()
            state = DashboardState.from_single_repo(repo, poll_interval=0.05)
            server, thread, port = _start_server(state)
            try:
                status, _, body = _http_request(port, "GET", "/api/snapshot")
                self.assertEqual(status, 200)
                snap = json.loads(body.decode("utf-8"))
                self.assertEqual(snap["repos"][0]["tasks"], [])
                self.assertEqual(snap["repos"][0]["pr_triages"], [])
                self.assertFalse((repo / ".claimd" / "state.db").exists())

                code, headers, sse_body = _http_request(port, "GET", "/api/logs/stream?repo=0")
                self.assertEqual(code, 200)
                self.assertIn("text/event-stream", headers.get("content-type", ""))
                sse_text = sse_body.decode("utf-8")
                self.assertIn("event: info", sse_text)
                self.assertIn("event: end", sse_text)
            finally:
                _stop_server(server, thread)


class UiCliParserTests(unittest.TestCase):
    def test_parser_accepts_ui_flags_and_defaults(self) -> None:
        parser = cli.build_parser()

        defaults = parser.parse_args(["ui"])
        self.assertEqual(defaults.command, "ui")
        self.assertFalse(defaults.all)
        self.assertIsNone(defaults.manifest)
        self.assertEqual(defaults.host, "127.0.0.1")
        self.assertEqual(defaults.port, 8787)
        self.assertFalse(defaults.open)
        self.assertIs(defaults.handler, cli.command_ui)

        custom = parser.parse_args(
            [
                "ui",
                "--all",
                "--manifest",
                "/tmp/repos.toml",
                "--host",
                "0.0.0.0",
                "--port",
                "9090",
                "--open",
            ]
        )
        self.assertTrue(custom.all)
        self.assertEqual(custom.manifest, "/tmp/repos.toml")
        self.assertEqual(custom.host, "0.0.0.0")
        self.assertEqual(custom.port, 9090)
        self.assertTrue(custom.open)


if __name__ == "__main__":
    unittest.main()
