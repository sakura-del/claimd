from __future__ import annotations
import json
import os
import signal
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=5000;

CREATE TABLE IF NOT EXISTS issue_tasks (
    issue_number        INTEGER PRIMARY KEY,
    status              TEXT NOT NULL,          -- CLAIMED | WARNED | PR_OPENED | NEEDS_DECISION | RELEASED | CLOSED
    epoch               INTEGER NOT NULL DEFAULT 1,
    worker_pgid         INTEGER,                -- 独立进程组 ID，用于强杀整棵子进程树
    session_id          TEXT,                   -- 编码代理原生 session_id
    session_provider    TEXT,                   -- 写入 session_id 的后端（claude/codex/antigravity/...）
    worktree_path       TEXT NOT NULL,
    branch_name         TEXT NOT NULL,
    pr_number           INTEGER,
    last_handled_sha    TEXT,                   -- 已完成聚合判定或已触发修复的 PR Commit SHA
    green_notified_sha  TEXT,                   -- 已发送全绿通知的 SHA（防重复评论）
    fix_rounds          INTEGER NOT NULL DEFAULT 0,
    total_cost_usd      REAL NOT NULL DEFAULT 0.0,   -- 该 Issue 累计 claude 成本（USD）
    total_turns         INTEGER NOT NULL DEFAULT 0,  -- 该 Issue 累计 claude 轮次
    phase               TEXT NOT NULL DEFAULT '',
    phase_detail        TEXT NOT NULL DEFAULT '',
    phase_updated_at    INTEGER,
    allow_flags         TEXT NOT NULL DEFAULT '[]',
    claimed_at          INTEGER NOT NULL,
    warned_at           INTEGER,
    needs_decision_at   INTEGER,
    lease_until         INTEGER NOT NULL,
    takeover_at         INTEGER,
    updated_at          INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS ci_incidents (
    fingerprint         TEXT PRIMARY KEY,
    issue_number        INTEGER NOT NULL,
    last_run_id         INTEGER NOT NULL,
    created_at          INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS worker_failures (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_number        INTEGER NOT NULL,
    epoch               INTEGER NOT NULL,
    failed_at           INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS task_usage (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_number        INTEGER NOT NULL,
    cost_usd            REAL NOT NULL DEFAULT 0.0,
    num_turns           INTEGER NOT NULL DEFAULT 0,
    created_at          INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS pr_triages (
    pr_number           INTEGER PRIMARY KEY,
    last_triaged_sha    TEXT NOT NULL,               -- 按 head_sha 去重；新 push 自动重审
    verdict             TEXT NOT NULL,               -- MERGE_READY | NEEDS_FIXES | LOW_VALUE | NEEDS_DECISION
    hard_flags          TEXT NOT NULL DEFAULT '[]',  -- 命中确定性硬门禁项（JSON 列表）
    cost_usd            REAL NOT NULL DEFAULT 0.0,
    num_turns           INTEGER NOT NULL DEFAULT 0,
    triaged_at          INTEGER NOT NULL
);
"""


def ensure_migrations(conn: sqlite3.Connection) -> None:
    """既有 state.db 只做幂等列迁移，绝不删表或重建数据。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(issue_tasks)").fetchall()}
    migrations = {
        "worker_slot": "ALTER TABLE issue_tasks ADD COLUMN worker_slot INTEGER DEFAULT 0",
        "session_provider": "ALTER TABLE issue_tasks ADD COLUMN session_provider TEXT",
        "total_cost_usd": (
            "ALTER TABLE issue_tasks ADD COLUMN total_cost_usd REAL NOT NULL DEFAULT 0.0"
        ),
        "total_turns": (
            "ALTER TABLE issue_tasks ADD COLUMN total_turns INTEGER NOT NULL DEFAULT 0"
        ),
        "phase": "ALTER TABLE issue_tasks ADD COLUMN phase TEXT NOT NULL DEFAULT ''",
        "phase_detail": "ALTER TABLE issue_tasks ADD COLUMN phase_detail TEXT NOT NULL DEFAULT ''",
        "phase_updated_at": "ALTER TABLE issue_tasks ADD COLUMN phase_updated_at INTEGER",
    }
    for column, ddl in migrations.items():
        if column not in cols:
            conn.execute(ddl)


def connect_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_SQL)
    ensure_migrations(conn)
    return conn


def _killpg() -> Callable[[int, int], None] | None:
    """Return the POSIX process-group killer, or None on Windows/test doubles."""
    return os.killpg if callable(getattr(os, "killpg", None)) else None


def _is_process_alive_windows(pid: int) -> bool:
    """Probe a Windows process without sending it a signal."""
    import ctypes
    from ctypes import wintypes

    process_query_limited_information = 0x1000
    still_active = 259
    handle = ctypes.windll.kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == still_active
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def is_pgid_alive(pgid: int | None) -> bool:
    if not pgid or pgid <= 0:
        return False
    try:
        killer = _killpg()
        if killer is not None:
            killer(pgid, 0)
        elif os.name == "nt":
            return _is_process_alive_windows(pgid)
        else:
            os.kill(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def kill_worker_pgid(pgid: int | None) -> None:
    """Terminate a worker tree on POSIX; use its PID as a safe Windows fallback."""
    if not is_pgid_alive(pgid):
        return
    assert pgid is not None
    killer = _killpg()
    try:
        if killer is not None:
            killer(pgid, signal.SIGTERM)
        else:
            os.kill(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.time() + 4.0
    while time.time() < deadline:
        if not is_pgid_alive(pgid):
            return
        time.sleep(0.2)
    try:
        if killer is not None:
            killer(pgid, signal.SIGKILL)
        else:
            os.kill(pgid, signal.SIGTERM)
    except ProcessLookupError:
        pass


class TaskStore:
    def __init__(self, db_path: Path):
        self.conn = connect_db(db_path)

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "TaskStore":
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        self.close()

    def get_task(self, issue_number: int) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM issue_tasks WHERE issue_number = ?", (issue_number,)
        ).fetchone()
        return dict(row) if row else None

    def list_by_statuses(self, statuses: tuple[str, ...]) -> list[dict[str, Any]]:
        placeholders = ",".join("?" for _ in statuses)
        rows = self.conn.execute(
            f"SELECT * FROM issue_tasks WHERE status IN ({placeholders})", statuses
        ).fetchall()
        return [dict(r) for r in rows]

    def count_running_workers(self) -> int:
        rows = self.conn.execute(
            "SELECT issue_number, worker_pgid FROM issue_tasks WHERE worker_pgid IS NOT NULL"
        ).fetchall()
        alive = 0
        for r in rows:
            if is_pgid_alive(r["worker_pgid"]):
                alive += 1
            else:
                self.conn.execute(
                    "UPDATE issue_tasks SET worker_pgid = NULL WHERE issue_number = ?",
                    (r["issue_number"],),
                )
        return alive

    def allocate_worker_slot(self, max_workers: int) -> int:
        """分配未被存活 Worker 占用的槽位；历史缺失值按槽位 0 兼容。"""
        rows = self.conn.execute(
            "SELECT worker_pgid, worker_slot FROM issue_tasks WHERE worker_pgid IS NOT NULL"
        ).fetchall()
        used = {
            int(r["worker_slot"])
            for r in rows
            if r["worker_slot"] is not None and is_pgid_alive(r["worker_pgid"])
        }
        for slot in range(max_workers):
            if slot not in used:
                return slot
        return 0

    def try_claim_issue(
        self,
        issue_number: int,
        worktree_root: Path,
        allow_flags: list[str],
        lease_sec: int,
        branch_prefix: str = "agent/issue-",
    ) -> dict[str, Any] | None:
        """使用 BEGIN IMMEDIATE 事务原子抢锁"""
        now = int(time.time())
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            existing = self.get_task(issue_number)
            if existing and existing["status"] in ("CLAIMED", "WARNED", "PR_OPENED", "NEEDS_DECISION"):
                self.conn.execute("ROLLBACK")
                return None

            epoch = (existing["epoch"] + 1) if existing else 1
            branch = f"{branch_prefix}{issue_number}"
            wt_path = str((worktree_root / f"issue-{issue_number}-e{epoch}").resolve())

            self.conn.execute(
                """
                INSERT INTO issue_tasks (
                    issue_number, status, epoch, worker_pgid, session_id, session_provider,
                    worktree_path, branch_name, pr_number, last_handled_sha,
                    green_notified_sha, fix_rounds, allow_flags,
                    claimed_at, warned_at, needs_decision_at, lease_until, takeover_at, updated_at
                ) VALUES (?, 'CLAIMED', ?, NULL, NULL, NULL, ?, ?, NULL, NULL, NULL, 0, ?, ?, NULL, NULL, ?, NULL, ?)
                ON CONFLICT(issue_number) DO UPDATE SET
                    status = 'CLAIMED',
                    epoch = excluded.epoch,
                    worker_pgid = NULL,
                    session_id = NULL,
                    session_provider = NULL,
                    worktree_path = excluded.worktree_path,
                    branch_name = excluded.branch_name,
                    pr_number = NULL,
                    last_handled_sha = NULL,
                    green_notified_sha = NULL,
                    worker_slot = 0,
                    fix_rounds = 0,
                    phase = '',
                    phase_detail = '',
                    phase_updated_at = NULL,
                    allow_flags = excluded.allow_flags,
                    claimed_at = excluded.claimed_at,
                    warned_at = NULL,
                    needs_decision_at = NULL,
                    lease_until = excluded.lease_until,
                    takeover_at = NULL,
                    updated_at = excluded.updated_at
                """,
                (
                    issue_number,
                    epoch,
                    wt_path,
                    branch,
                    json.dumps(allow_flags),
                    now,
                    now + lease_sec,
                    now,
                ),
            )
            self.conn.execute("COMMIT")
            return self.get_task(issue_number)
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def verify_epoch(self, issue_number: int, expected_epoch: int) -> bool:
        task = self.get_task(issue_number)
        if not task:
            return False
        return (
            task["epoch"] == expected_epoch
            and task["status"] not in ("RELEASED", "CLOSED", "FAILED")
        )

    def update_fields(self, issue_number: int, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = int(time.time())
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [issue_number]
        self.conn.execute(f"UPDATE issue_tasks SET {cols} WHERE issue_number = ?", vals)

    def set_phase(self, issue_number: int, phase: str, detail: str = "") -> None:
        now = int(time.time())
        self.conn.execute(
            "UPDATE issue_tasks "
            "SET phase = ?, phase_detail = ?, phase_updated_at = ?, updated_at = ? "
            "WHERE issue_number = ?",
            (phase, detail, now, now, issue_number),
        )

    def record_worker_failure(self, issue_number: int, epoch: int) -> None:
        self.conn.execute(
            "INSERT INTO worker_failures (issue_number, epoch, failed_at) VALUES (?, ?, ?)",
            (issue_number, epoch, int(time.time())),
        )

    def add_task_usage(self, issue_number: int, cost_usd: float, num_turns: int) -> None:
        """追加一条用量记录，并累加到 issue_tasks 的累计字段（单事务）。"""
        now = int(time.time())
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                "INSERT INTO task_usage (issue_number, cost_usd, num_turns, created_at)"
                " VALUES (?, ?, ?, ?)",
                (issue_number, float(cost_usd), int(num_turns), now),
            )
            self.conn.execute(
                "UPDATE issue_tasks SET total_cost_usd = total_cost_usd + ?,"
                " total_turns = total_turns + ?, updated_at = ? WHERE issue_number = ?",
                (float(cost_usd), int(num_turns), now, issue_number),
            )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def sum_daily_cost(self, since_ts: int) -> float:
        row = self.conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0.0) AS total FROM task_usage WHERE created_at >= ?",
            (int(since_ts),),
        ).fetchone()
        return float(row["total"]) if row else 0.0

    def sum_issue_cost(self, issue_number: int) -> float:
        row = self.conn.execute(
            "SELECT total_cost_usd FROM issue_tasks WHERE issue_number = ?", (issue_number,)
        ).fetchone()
        return float(row["total_cost_usd"]) if row else 0.0

    def get_pr_triage(self, pr_number: int) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM pr_triages WHERE pr_number = ?", (int(pr_number),)
        ).fetchone()
        return dict(row) if row else None

    def list_recent_pr_triages(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM pr_triages ORDER BY triaged_at DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]

    def record_pr_triage(
        self,
        pr_number: int,
        sha: str,
        verdict: str,
        hard_flags: list[str],
        cost_usd: float,
        num_turns: int,
    ) -> None:
        """按 PR 记录最近一次预审结果；同一 PR 重审时覆盖旧行，保留最新 SHA。"""
        now = int(time.time())
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                """
                INSERT INTO pr_triages (
                    pr_number, last_triaged_sha, verdict, hard_flags,
                    cost_usd, num_turns, triaged_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(pr_number) DO UPDATE SET
                    last_triaged_sha = excluded.last_triaged_sha,
                    verdict = excluded.verdict,
                    hard_flags = excluded.hard_flags,
                    cost_usd = excluded.cost_usd,
                    num_turns = excluded.num_turns,
                    triaged_at = excluded.triaged_at
                """,
                (
                    int(pr_number),
                    sha,
                    verdict,
                    json.dumps(hard_flags, ensure_ascii=False),
                    float(cost_usd),
                    int(num_turns),
                    now,
                ),
            )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def count_recent_failures(self, issue_number: int, window_hours: int) -> int:
        since = int(time.time()) - window_hours * 3600
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM worker_failures WHERE issue_number = ? AND failed_at >= ?",
            (issue_number, since),
        ).fetchone()
        return int(row["n"]) if row else 0
