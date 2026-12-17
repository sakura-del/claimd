"""Zero-dependency read-only Web + SSE dashboard for claimd.

Serves a single-file offline HTML/CSS/JS dashboard, a JSON snapshot endpoint,
and a Server-Sent Events log stream using only the Python 3.11+ standard library.
Strictly read-only: non-GET HTTP methods are rejected with 405 and SQLite
databases are opened in read-only URI mode.
"""

from __future__ import annotations

import codecs
import json
import re
import sqlite3
import subprocess
import threading
import time
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from .cli import (
    _file_identity,
    _find_latest_issue_log,
    _read_bytes_from,
    _read_tail_lines,
    _status_daemon,
)
from .config import Config, load_config
from .db import is_pgid_alive
from .multi import MultiRepoConfig, load_multi_config

_INT_RE = re.compile(r"^-?\d+$")
_POS_INT_RE = re.compile(r"^\d+$")
_GITHUB_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_GITHUB_REMOTE_RE = re.compile(
    r"(?:^git@github\.com:|^ssh://git@github\.com/|^https?://(?:[^@/]+@)?github\.com/)"
    r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)
_MAX_TAIL_LINES = 5000


def _detect_github_repo(repo_root: Path) -> str | None:
    """Best-effort local-only parse of origin remote URL -> 'owner/repo'."""
    try:
        res = subprocess.run(
            ["git", "config", "--get", "remote.origin.url"],
            cwd=repo_root,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    url = res.stdout.strip()
    match = _GITHUB_REMOTE_RE.match(url)
    if not match:
        return None
    slug = match.group(1)
    return slug if _GITHUB_SLUG_RE.fullmatch(slug) else None


def _task_sort_key(task: dict[str, Any]) -> tuple[int, int, int]:
    """Order active workers and alerts first, then open tasks, then closed."""
    status = str(task.get("status") or "")
    alive = bool(task.get("worker_alive"))
    if alive:
        bucket = 0
    elif status == "NEEDS_DECISION":
        bucket = 1
    elif status == "FAILED":
        bucket = 2
    elif status in ("CLAIMED", "WARNED"):
        bucket = 3
    elif status == "PR_OPENED":
        bucket = 4
    elif status == "RELEASED":
        bucket = 5
    else:
        bucket = 6
    updated = int(task.get("updated_at") or 0)
    issue_num = int(task.get("issue_number") or 0)
    return (bucket, -updated, issue_num)


def _open_readonly_sqlite(db_path: Path) -> sqlite3.Connection:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _parse_hard_flags(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw]
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        parsed = json.loads(raw)
        return [str(x) for x in parsed] if isinstance(parsed, list) else []
    except json.JSONDecodeError:
        return []


def _read_repo_snapshot(
    cfg: Config,
    index: int,
    github_repo: str | None,
    now: int,
) -> dict[str, Any]:
    tasks: list[dict[str, Any]] = []
    pr_triages: list[dict[str, Any]] = []
    active_workers = 0
    closed_tasks = 0
    needs_decision = 0
    failed = 0
    daily_cost = 0.0

    if cfg.db_path.is_file():
        conn = _open_readonly_sqlite(cfg.db_path)
        try:
            try:
                rows = conn.execute(
                    "SELECT * FROM issue_tasks ORDER BY updated_at DESC"
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []

            for row in rows:
                keys = set(row.keys())
                pgid = row["worker_pgid"] if "worker_pgid" in keys else None
                alive = is_pgid_alive(pgid)
                status = str(row["status"])
                if alive:
                    active_workers += 1
                if status == "CLOSED":
                    closed_tasks += 1
                elif status == "NEEDS_DECISION":
                    needs_decision += 1
                elif status == "FAILED":
                    failed += 1

                tasks.append(
                    {
                        "issue_number": int(row["issue_number"]),
                        "status": status,
                        "phase": str(row["phase"] or "") if "phase" in keys else "",
                        "phase_detail": str(row["phase_detail"] or "") if "phase_detail" in keys else "",
                        "phase_updated_at": row["phase_updated_at"] if "phase_updated_at" in keys else None,
                        "pr_number": row["pr_number"] if "pr_number" in keys else None,
                        "session_provider": (row["session_provider"] or None) if "session_provider" in keys else None,
                        "total_cost_usd": round(
                            float(row["total_cost_usd"] or 0.0) if "total_cost_usd" in keys else 0.0,
                            6,
                        ),
                        "total_turns": int(row["total_turns"] or 0) if "total_turns" in keys else 0,
                        "epoch": int(row["epoch"]) if "epoch" in keys else 1,
                        "worker_slot": int(row["worker_slot"] or 0) if "worker_slot" in keys else 0,
                        "worker_alive": alive,
                        "fix_rounds": int(row["fix_rounds"] or 0) if "fix_rounds" in keys else 0,
                        "branch_name": str(row["branch_name"] or "") if "branch_name" in keys else "",
                        "lease_until": row["lease_until"] if "lease_until" in keys else None,
                        "updated_at": int(row["updated_at"] or 0) if "updated_at" in keys else 0,
                    }
                )

            tasks.sort(key=_task_sort_key)

            try:
                cost_row = conn.execute(
                    "SELECT COALESCE(SUM(cost_usd), 0.0) AS total "
                    "FROM task_usage WHERE created_at >= ?",
                    (now - 24 * 3600,),
                ).fetchone()
                if cost_row is not None:
                    daily_cost = float(cost_row["total"] or 0.0)
            except sqlite3.OperationalError:
                daily_cost = 0.0

            try:
                triage_rows = conn.execute(
                    "SELECT pr_number, last_triaged_sha, verdict, hard_flags, "
                    "cost_usd, num_turns, triaged_at "
                    "FROM pr_triages ORDER BY triaged_at DESC LIMIT 20"
                ).fetchall()
            except sqlite3.OperationalError:
                triage_rows = []

            for tr in triage_rows:
                pr_triages.append(
                    {
                        "pr_number": int(tr["pr_number"]),
                        "last_triaged_sha": str(tr["last_triaged_sha"] or ""),
                        "verdict": str(tr["verdict"] or ""),
                        "hard_flags": _parse_hard_flags(tr["hard_flags"]),
                        "cost_usd": round(float(tr["cost_usd"] or 0.0), 6),
                        "num_turns": int(tr["num_turns"] or 0),
                        "triaged_at": int(tr["triaged_at"] or 0),
                    }
                )
        finally:
            conn.close()

    daemon_summary = _status_daemon(cfg, active_workers, closed_tasks, daily_cost)
    return {
        "index": index,
        "name": cfg.repo_root.name or str(cfg.repo_root),
        "repo_root": str(cfg.repo_root),
        "github_repo": github_repo,
        "has_daemon_log": cfg.log_file is not None,
        "daemon": daemon_summary,
        "counts": {
            "active_workers": active_workers,
            "needs_decision": needs_decision,
            "failed": failed,
            "closed_tasks": closed_tasks,
            "tasks": len(tasks),
        },
        "tasks": tasks,
        "pr_triages": pr_triages,
    }


@dataclass
class DashboardState:
    """Immutable repository configuration list and read-only snapshot builder."""

    configs: tuple[Config, ...]
    mode: str = "single"
    manifest_path: Path | None = None
    max_total_workers: int = 0
    poll_interval: float = 0.25
    keepalive_interval: float = 15.0
    _github_repos: dict[Path, str | None] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.max_total_workers <= 0 and self.configs:
            self.max_total_workers = sum(c.max_concurrent_workers for c in self.configs)
        for cfg in self.configs:
            self._github_repos[cfg.repo_root] = _detect_github_repo(cfg.repo_root)

    @classmethod
    def from_single_repo(cls, repo_root: str | Path | None = None, **kwargs: Any) -> "DashboardState":
        cfg = load_config(repo_root)
        return cls(
            configs=(cfg,),
            mode="single",
            manifest_path=None,
            max_total_workers=cfg.max_concurrent_workers,
            **kwargs,
        )

    @classmethod
    def from_multi_config(cls, multi: MultiRepoConfig, **kwargs: Any) -> "DashboardState":
        configs = tuple(load_config(root) for root in multi.repo_roots)
        return cls(
            configs=configs,
            mode="multi",
            manifest_path=multi.manifest_path,
            max_total_workers=multi.max_total_workers,
            **kwargs,
        )

    @classmethod
    def from_manifest(cls, manifest: str | Path | None = None, **kwargs: Any) -> "DashboardState":
        return cls.from_multi_config(load_multi_config(manifest), **kwargs)

    def build_snapshot(self) -> dict[str, Any]:
        now = int(time.time())
        repos = [
            _read_repo_snapshot(cfg, idx, self._github_repos.get(cfg.repo_root), now)
            for idx, cfg in enumerate(self.configs)
        ]
        totals = {
            "active_workers": sum(r["counts"]["active_workers"] for r in repos),
            "needs_decision": sum(r["counts"]["needs_decision"] for r in repos),
            "failed": sum(r["counts"]["failed"] for r in repos),
            "closed_tasks": sum(r["counts"]["closed_tasks"] for r in repos),
            "tasks": sum(r["counts"]["tasks"] for r in repos),
            "daily_cost_usd": round(sum(float(r["daemon"]["daily_cost_usd"]) for r in repos), 6),
        }
        return {
            "generated_at": now,
            "mode": self.mode,
            "manifest": str(self.manifest_path) if self.manifest_path is not None else None,
            "max_total_workers": self.max_total_workers,
            "totals": totals,
            "repos": repos,
        }


class DashboardHTTPServer(ThreadingHTTPServer):
    """Multi-threaded HTTP server with cooperative shutdown for active SSE streams."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_class: type[BaseHTTPRequestHandler],
        state: DashboardState,
    ) -> None:
        self.state = state
        self.stop_event = threading.Event()
        super().__init__(server_address, handler_class)

    def shutdown(self) -> None:
        self.stop_event.set()
        super().shutdown()


class DashboardRequestHandler(BaseHTTPRequestHandler):
    """Strictly read-only HTTP request handler for the claimd dashboard."""

    server: DashboardHTTPServer

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        # Keep stdout/stderr clean during dashboard operation and unit tests.
        return

    def __getattr__(self, name: str) -> Any:
        # Reject every non-GET HTTP verb (POST, PUT, PATCH, DELETE, OPTIONS, HEAD, etc.)
        # with 405 Method Not Allowed instead of 501.
        if name.startswith("do_") and name != "do_GET":
            return self._reject_method
        raise AttributeError(name)

    def _reject_method(self) -> None:
        raw_len = self.headers.get("Content-Length")
        if raw_len and _POS_INT_RE.fullmatch(raw_len.strip()):
            length = int(raw_len.strip())
            if 0 < length <= 65536:
                try:
                    self.rfile.read(length)
                except OSError:
                    pass
        payload = json.dumps({"error": "Method Not Allowed (read-only dashboard)"}).encode("utf-8")
        self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
        self.send_header("Allow", "GET")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def _send_json(self, status: HTTPStatus, data: Any) -> None:
        payload = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(payload)

    def _send_html(self, html: str) -> None:
        payload = html.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; "
            "script-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:",
        )
        self.end_headers()
        self.wfile.write(payload)

    def _write_sse_raw(self, raw: bytes) -> bool:
        try:
            self.wfile.write(raw)
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return False

    def _send_sse(self, data: str, event: str | None = None) -> bool:
        lines: list[str] = []
        if event:
            lines.append(f"event: {event}")
        if data == "":
            lines.append("data: ")
        else:
            for part in data.replace("\r\n", "\n").split("\n"):
                lines.append(f"data: {part}")
        frame = ("\n".join(lines) + "\n\n").encode("utf-8")
        return self._write_sse_raw(frame)

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        if path == "/":
            self._send_html(DASHBOARD_HTML)
            return
        if path == "/api/snapshot":
            self._send_json(HTTPStatus.OK, self.server.state.build_snapshot())
            return
        if path == "/api/logs/stream":
            query = parse_qs(parsed.query, keep_blank_values=True)
            self._handle_log_stream(query)
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not Found"})

    def _handle_log_stream(self, query: dict[str, list[str]]) -> None:
        state = self.server.state
        configs = state.configs

        # Strictly validate repo as an integer index into configured repos.
        if "repo" not in query:
            repo_idx = 0
        else:
            raw_repo = query["repo"][0]
            if not _INT_RE.fullmatch(raw_repo):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "repo must be an integer index"})
                return
            repo_idx = int(raw_repo)

        if repo_idx < 0 or repo_idx >= len(configs):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"repo index out of range: {repo_idx}"})
            return

        issue_num: int | None = None
        if "issue" in query and query["issue"][0] != "":
            raw_issue = query["issue"][0]
            if not _POS_INT_RE.fullmatch(raw_issue) or int(raw_issue) <= 0:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "issue must be a positive integer"})
                return
            issue_num = int(raw_issue)

        tail = 200
        if "tail" in query and query["tail"][0] != "":
            raw_tail = query["tail"][0]
            if not _POS_INT_RE.fullmatch(raw_tail):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "tail must be a non-negative integer"})
                return
            tail = min(int(raw_tail), _MAX_TAIL_LINES)

        cfg = configs[repo_idx]

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()

        if issue_num is not None:
            logs_dir = cfg.logs_dir
            resolve_path: Callable[[], Path | None] = lambda: _find_latest_issue_log(
                logs_dir, issue_num
            )
            waiting_msg = f"Waiting for worker log for issue #{issue_num}..."
        else:
            if cfg.log_file is None:
                self._send_sse(
                    "Daemon log_file is not configured for this repository. "
                    "Set [daemon].log_file in .claimd.toml (or CLAIMD_LOG_FILE), "
                    "or select a task to stream its worker log.",
                    event="info",
                )
                self._send_sse("unconfigured", event="end")
                return
            daemon_log = cfg.log_file
            resolve_path = lambda: daemon_log
            waiting_msg = f"Waiting for daemon log file ({daemon_log.name})..."

        self._stream_sse_file(
            resolve_path=resolve_path,
            repo_idx=repo_idx,
            issue_num=issue_num,
            tail=tail,
            waiting_msg=waiting_msg,
        )

    def _stream_sse_file(
        self,
        *,
        resolve_path: Callable[[], Path | None],
        repo_idx: int,
        issue_num: int | None,
        tail: int,
        waiting_msg: str,
    ) -> None:
        state = self.server.state
        stop_event = self.server.stop_event
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        partial = ""
        current_path = resolve_path()
        offset = 0
        last_id: tuple[int, int, int] | None = None
        last_sent_at = time.monotonic()

        def emit_bytes(chunk: bytes) -> bool:
            nonlocal partial, last_sent_at
            if not chunk:
                return True
            text = decoder.decode(chunk).replace("\r\n", "\n")
            if not text:
                return True
            partial += text
            while "\n" in partial:
                line, partial = partial.split("\n", 1)
                if not self._send_sse(line):
                    return False
                last_sent_at = time.monotonic()
            return True

        def flush_partial() -> bool:
            nonlocal partial, last_sent_at
            rem = decoder.decode(b"", final=True).replace("\r\n", "\n")
            decoder.reset()
            partial += rem
            if partial:
                for line in partial.split("\n"):
                    if line:
                        if not self._send_sse(line):
                            return False
                        last_sent_at = time.monotonic()
                partial = ""
            return True

        if current_path is not None and current_path.is_file():
            meta = json.dumps({"repo": repo_idx, "issue": issue_num, "file": current_path.name})
            if not self._send_sse(meta, event="meta"):
                return
            try:
                lines, offset = _read_tail_lines(current_path, tail)
            except OSError:
                lines, offset = [], 0
            for ln in lines:
                if not self._send_sse(ln.rstrip("\r\n")):
                    return
            last_id = _file_identity(current_path)
            last_sent_at = time.monotonic()
        else:
            if not self._send_sse(waiting_msg, event="info"):
                return
            current_path = None
            last_sent_at = time.monotonic()

        while not stop_event.is_set():
            if stop_event.wait(state.poll_interval):
                break

            if current_path is None:
                candidate = resolve_path()
                if candidate is not None and candidate.is_file():
                    current_path = candidate
                    offset = 0
                    last_id = None
                    decoder.reset()
                    partial = ""
                    meta = json.dumps(
                        {"repo": repo_idx, "issue": issue_num, "file": current_path.name}
                    )
                    if not self._send_sse(meta, event="meta"):
                        return
                    last_sent_at = time.monotonic()
                else:
                    if time.monotonic() - last_sent_at >= state.keepalive_interval:
                        if not self._write_sse_raw(b": keepalive\n\n"):
                            return
                        last_sent_at = time.monotonic()
                    continue

            latest = resolve_path()
            if latest is not None and latest != current_path and latest.is_file():
                data, offset = _read_bytes_from(current_path, offset)
                if not emit_bytes(data) or not flush_partial():
                    return
                current_path = latest
                offset = 0
                last_id = None
                decoder.reset()
                partial = ""
                switch_meta = json.dumps(
                    {"repo": repo_idx, "issue": issue_num, "file": current_path.name}
                )
                if not self._send_sse(switch_meta, event="switch"):
                    return
                last_sent_at = time.monotonic()

            ident = _file_identity(current_path)
            if ident is None:
                if time.monotonic() - last_sent_at >= state.keepalive_interval:
                    if not self._write_sse_raw(b": keepalive\n\n"):
                        return
                    last_sent_at = time.monotonic()
                continue

            dev, ino, size = ident
            rotated = (
                last_id is not None
                and ino != 0
                and (dev, ino) != (last_id[0], last_id[1])
            )
            truncated = size < offset
            if rotated or truncated:
                if not flush_partial():
                    return
                offset = 0
                decoder.reset()
                partial = ""
                rot_meta = json.dumps(
                    {
                        "repo": repo_idx,
                        "issue": issue_num,
                        "file": current_path.name,
                        "rotated": True,
                    }
                )
                if not self._send_sse(rot_meta, event="switch"):
                    return
                last_sent_at = time.monotonic()

            if size > offset:
                data, offset = _read_bytes_from(current_path, offset)
                if not emit_bytes(data):
                    return
            elif time.monotonic() - last_sent_at >= state.keepalive_interval:
                if not self._write_sse_raw(b": keepalive\n\n"):
                    return
                last_sent_at = time.monotonic()

            last_id = ident


def create_ui_server(
    state: DashboardState,
    host: str = "127.0.0.1",
    port: int = 8787,
) -> DashboardHTTPServer:
    """Create a bound read-only DashboardHTTPServer."""
    return DashboardHTTPServer((host, port), DashboardRequestHandler, state)


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>claimd dashboard</title>
<style>
  :root {
    --bg: #0d1117;
    --panel: #161b22;
    --panel-alt: #1c222b;
    --border: #30363d;
    --text: #e6edf3;
    --muted: #8b949e;
    --accent: #58a6ff;
    --green: #3fb950;
    --amber: #d29922;
    --orange: #f0883e;
    --red: #f85149;
    --purple: #bc8cff;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
    --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0;
    padding: 0;
    height: 100%;
    background: var(--bg);
    color: var(--text);
    font-family: var(--sans);
    font-size: 13px;
    line-height: 1.4;
  }
  .app {
    display: flex;
    flex-direction: column;
    height: 100vh;
    overflow: hidden;
  }
  .topbar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 10px 16px;
    background: var(--panel);
    border-bottom: 1px solid var(--border);
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 8px;
    font-weight: 700;
    font-size: 15px;
    letter-spacing: 0.2px;
  }
  .tag-ro {
    font-size: 10px;
    font-weight: 600;
    text-transform: uppercase;
    padding: 2px 6px;
    border-radius: 999px;
    background: rgba(88, 166, 255, 0.14);
    color: var(--accent);
    border: 1px solid rgba(88, 166, 255, 0.35);
  }
  .metrics {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 10px;
  }
  .metric {
    display: flex;
    align-items: center;
    gap: 6px;
    padding: 4px 10px;
    border-radius: 6px;
    background: var(--panel-alt);
    border: 1px solid var(--border);
    font-family: var(--mono);
    font-size: 12px;
  }
  .metric .label {
    color: var(--muted);
    font-family: var(--sans);
    font-size: 11px;
  }
  .metric.alert-warn {
    border-color: rgba(210, 153, 34, 0.7);
    background: rgba(210, 153, 34, 0.14);
    color: #f2cc60;
  }
  .metric.alert-fail {
    border-color: rgba(248, 81, 73, 0.7);
    background: rgba(248, 81, 73, 0.14);
    color: #ff7b72;
  }
  .sse-dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: var(--muted);
    display: inline-block;
  }
  .sse-dot.live { background: var(--green); box-shadow: 0 0 6px var(--green); }
  .sse-dot.connecting { background: var(--amber); }
  .sse-dot.error { background: var(--red); }

  .workspace {
    display: grid;
    grid-template-columns: minmax(320px, 35%) 1fr;
    flex: 1;
    min-height: 0;
  }
  @media (max-width: 880px) {
    .workspace {
      grid-template-columns: 1fr;
      grid-template-rows: 45% 55%;
    }
  }
  .left-pane {
    overflow-y: auto;
    border-right: 1px solid var(--border);
    background: var(--bg);
    padding: 10px;
  }
  .repo-group {
    margin-bottom: 14px;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--panel);
    overflow: hidden;
  }
  .repo-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 8px 10px;
    background: var(--panel-alt);
    border-bottom: 1px solid var(--border);
    cursor: pointer;
    user-select: none;
  }
  .repo-header:hover { background: #222933; }
  .repo-header.selected {
    box-shadow: inset 3px 0 0 var(--accent);
    background: rgba(88, 166, 255, 0.1);
  }
  .repo-name {
    font-weight: 600;
    font-size: 13px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .repo-meta {
    display: flex;
    align-items: center;
    gap: 8px;
    font-family: var(--mono);
    font-size: 11px;
    color: var(--muted);
    flex-shrink: 0;
  }
  .task-list {
    display: flex;
    flex-direction: column;
  }
  .task-empty {
    padding: 10px 12px;
    color: var(--muted);
    font-size: 12px;
  }
  .task-row {
    padding: 8px 10px;
    border-bottom: 1px solid rgba(48, 54, 61, 0.6);
    cursor: pointer;
    transition: background 0.12s ease;
  }
  .task-row:last-child { border-bottom: none; }
  .task-row:hover { background: rgba(255, 255, 255, 0.03); }
  .task-row.selected {
    box-shadow: inset 3px 0 0 var(--accent);
    background: rgba(88, 166, 255, 0.12);
  }
  .task-row.row-needs-decision {
    background: rgba(210, 153, 34, 0.1);
    box-shadow: inset 3px 0 0 var(--amber);
  }
  .task-row.row-failed {
    background: rgba(248, 81, 73, 0.1);
    box-shadow: inset 3px 0 0 var(--red);
  }
  .task-row.row-needs-decision.selected,
  .task-row.row-failed.selected {
    box-shadow: inset 3px 0 0 var(--accent);
  }
  .task-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
    margin-bottom: 4px;
  }
  .task-id {
    display: flex;
    align-items: center;
    gap: 6px;
    font-family: var(--mono);
    font-weight: 600;
  }
  .alive-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: var(--green);
    box-shadow: 0 0 6px var(--green);
    flex-shrink: 0;
  }
  .badge {
    display: inline-block;
    padding: 1px 6px;
    border-radius: 4px;
    font-family: var(--mono);
    font-size: 10px;
    font-weight: 600;
    border: 1px solid transparent;
  }
  .status-CLAIMED, .status-WARNED {
    background: rgba(88, 166, 255, 0.15);
    color: var(--accent);
    border-color: rgba(88, 166, 255, 0.35);
  }
  .status-PR_OPENED {
    background: rgba(63, 185, 80, 0.14);
    color: var(--green);
    border-color: rgba(63, 185, 80, 0.35);
  }
  .status-NEEDS_DECISION {
    background: rgba(210, 153, 34, 0.22);
    color: #f2cc60;
    border-color: rgba(210, 153, 34, 0.6);
  }
  .status-FAILED {
    background: rgba(248, 81, 73, 0.22);
    color: #ff7b72;
    border-color: rgba(248, 81, 73, 0.6);
  }
  .status-CLOSED, .status-RELEASED {
    background: rgba(139, 148, 158, 0.14);
    color: var(--muted);
    border-color: rgba(139, 148, 158, 0.3);
  }
  .phase-preparing { background: rgba(139, 148, 158, 0.2); color: #c9d1d9; }
  .phase-running_agent { background: rgba(88, 166, 255, 0.2); color: #79c0ff; }
  .phase-running_gate { background: rgba(188, 140, 255, 0.2); color: #d2a8ff; }
  .phase-pushing { background: rgba(188, 140, 255, 0.25); color: #e2c5ff; }
  .phase-waiting_ci { background: rgba(56, 139, 253, 0.15); color: #56d4dd; }
  .phase-fixing_pr { background: rgba(240, 136, 62, 0.22); color: #ffa657; }
  .phase-needs_decision { background: rgba(210, 153, 34, 0.22); color: #f2cc60; }
  .phase-failed { background: rgba(248, 81, 73, 0.22); color: #ff7b72; }
  .phase-done { background: rgba(63, 185, 80, 0.18); color: #56d364; }

  .task-phase-row {
    display: flex;
    align-items: center;
    gap: 6px;
    flex-wrap: wrap;
    margin-bottom: 4px;
  }
  .phase-detail {
    color: var(--muted);
    font-family: var(--mono);
    font-size: 11px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    max-width: 100%;
  }
  .task-foot {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    font-family: var(--mono);
    font-size: 11px;
    color: var(--muted);
  }
  .task-foot a {
    color: var(--accent);
    text-decoration: none;
  }
  .task-foot a:hover { text-decoration: underline; }

  .triage-section {
    border-top: 1px solid var(--border);
    padding: 6px 10px 8px;
    background: rgba(13, 17, 23, 0.45);
  }
  .triage-title {
    font-size: 10px;
    text-transform: uppercase;
    letter-spacing: 0.4px;
    color: var(--muted);
    margin-bottom: 4px;
  }
  .triage-item {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
    font-family: var(--mono);
    font-size: 11px;
    padding: 2px 0;
  }

  .right-pane {
    display: flex;
    flex-direction: column;
    min-width: 0;
    min-height: 0;
    background: #0a0d12;
  }
  .log-toolbar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 8px 12px;
    background: var(--panel);
    border-bottom: 1px solid var(--border);
  }
  .log-target {
    display: flex;
    align-items: center;
    gap: 8px;
    min-width: 0;
    font-family: var(--mono);
    font-size: 12px;
  }
  .log-file {
    color: var(--muted);
    font-size: 11px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .log-controls {
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .filter-input {
    background: var(--bg);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 5px;
    padding: 4px 8px;
    font-family: var(--mono);
    font-size: 12px;
    width: 190px;
  }
  .filter-input:focus {
    outline: none;
    border-color: var(--accent);
  }
  .btn {
    background: var(--panel-alt);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 5px;
    padding: 4px 10px;
    font-size: 12px;
    cursor: pointer;
  }
  .btn:hover { background: #262e39; }
  .btn.active {
    border-color: var(--accent);
    color: var(--accent);
    background: rgba(88, 166, 255, 0.12);
  }
  .log-viewer {
    flex: 1;
    overflow: auto;
    padding: 10px 12px;
    font-family: var(--mono);
    font-size: 12px;
    line-height: 1.45;
    white-space: pre-wrap;
    word-break: break-word;
  }
  .log-line { padding: 0 2px; }
  .log-line.info { color: var(--accent); font-style: italic; }
  .log-line.switch {
    color: var(--purple);
    border-top: 1px dashed var(--border);
    margin-top: 6px;
    padding-top: 4px;
  }
  .log-line.err { color: #ff7b72; }
  .log-line.warn { color: #f2cc60; }
</style>
</head>
<body>
<div class="app">
  <header class="topbar">
    <div class="brand">
      <span>claimd</span>
      <span class="tag-ro">read-only</span>
      <span id="mode-label" style="color: var(--muted); font-weight: 400; font-size: 12px;"></span>
    </div>
    <div class="metrics">
      <div class="metric" id="m-workers"><span class="label">Active</span><strong id="v-workers">0/0</strong></div>
      <div class="metric" id="m-decision"><span class="label">Needs Decision</span><strong id="v-decision">0</strong></div>
      <div class="metric" id="m-failed"><span class="label">Failed</span><strong id="v-failed">0</strong></div>
      <div class="metric"><span class="label">24h Cost</span><strong id="v-cost">$0.00</strong></div>
      <div class="metric"><span class="sse-dot" id="sse-dot"></span><span id="sse-state">idle</span></div>
    </div>
  </header>

  <main class="workspace">
    <section class="left-pane" id="repo-list" aria-label="Repositories and tasks"></section>
    <section class="right-pane" aria-label="Live log viewer">
      <div class="log-toolbar">
        <div class="log-target">
          <strong id="log-title">Select a repository or task</strong>
          <span class="log-file" id="log-file"></span>
        </div>
        <div class="log-controls">
          <input id="log-filter" class="filter-input" type="search" placeholder="Filter logs..." aria-label="Filter logs">
          <button id="btn-autoscroll" class="btn active" type="button">Auto-scroll: ON</button>
          <button id="btn-clear" class="btn" type="button">Clear</button>
        </div>
      </div>
      <div id="log-viewer" class="log-viewer" role="log" aria-live="polite"></div>
    </section>
  </main>
</div>

<script>
(function() {
  const MAX_LOG_LINES = 5000;
  let snapshot = null;
  let selected = null; // { repo: number, issue: number | null, label: string }
  let eventSource = null;
  let autoScroll = true;
  let filterText = "";
  let logEntries = []; // { text: string, kind: "line" | "info" | "switch" }
  let snapshotInFlight = false;

  const elRepoList = document.getElementById("repo-list");
  const elLogViewer = document.getElementById("log-viewer");
  const elLogTitle = document.getElementById("log-title");
  const elLogFile = document.getElementById("log-file");
  const elLogFilter = document.getElementById("log-filter");
  const elBtnAutoScroll = document.getElementById("btn-autoscroll");
  const elBtnClear = document.getElementById("btn-clear");
  const elSseDot = document.getElementById("sse-dot");
  const elSseState = document.getElementById("sse-state");

  function setSseState(state, dotClass) {
    elSseState.textContent = state;
    elSseDot.className = "sse-dot" + (dotClass ? " " + dotClass : "");
  }

  function formatDuration(tsSec) {
    if (!tsSec) return "";
    const diff = Math.max(0, Math.floor(Date.now() / 1000) - Number(tsSec));
    if (diff < 60) return diff + "s";
    const mins = Math.floor(diff / 60);
    const secs = diff % 60;
    if (mins < 60) return mins + "m " + String(secs).padStart(2, "0") + "s";
    const hrs = Math.floor(mins / 60);
    const remMins = mins % 60;
    if (hrs < 24) return hrs + "h " + String(remMins).padStart(2, "0") + "m";
    const days = Math.floor(hrs / 24);
    return days + "d " + (hrs % 24) + "h";
  }

  function formatCost(usd) {
    const val = Number(usd || 0);
    return "$" + (val >= 0.01 || val === 0 ? val.toFixed(2) : val.toFixed(4));
  }

  function classifyLine(text, kind) {
    if (kind !== "line") return kind;
    const upper = text.toUpperCase();
    if (upper.includes("[ERROR]") || upper.includes("TRACEBACK") || upper.includes(" ERROR ")) return "err";
    if (upper.includes("[WARNING]") || upper.includes("NEEDS_DECISION")) return "warn";
    return "";
  }

  function matchesFilter(entry) {
    if (!filterText) return true;
    return entry.text.toLowerCase().includes(filterText);
  }

  function createLogNode(entry) {
    const div = document.createElement("div");
    const cls = classifyLine(entry.text, entry.kind);
    div.className = "log-line" + (cls ? " " + cls : "");
    div.textContent = entry.text;
    return div;
  }

  function renderLogsFull() {
    elLogViewer.textContent = "";
    const frag = document.createDocumentFragment();
    for (let i = 0; i < logEntries.length; i++) {
      if (matchesFilter(logEntries[i])) {
        frag.appendChild(createLogNode(logEntries[i]));
      }
    }
    elLogViewer.appendChild(frag);
    if (autoScroll) {
      elLogViewer.scrollTop = elLogViewer.scrollHeight;
    }
  }

  function appendLog(text, kind) {
    const entry = { text: String(text), kind: kind || "line" };
    logEntries.push(entry);
    if (logEntries.length > MAX_LOG_LINES) {
      logEntries.shift();
      if (elLogViewer.firstChild) {
        elLogViewer.removeChild(elLogViewer.firstChild);
      }
    }
    if (matchesFilter(entry)) {
      elLogViewer.appendChild(createLogNode(entry));
      if (autoScroll) {
        elLogViewer.scrollTop = elLogViewer.scrollHeight;
      }
    }
  }

  function connectStream(repoIdx, issueNum, label) {
    if (eventSource) {
      eventSource.close();
      eventSource = null;
    }
    selected = { repo: repoIdx, issue: issueNum, label: label };
    elLogTitle.textContent = label;
    elLogFile.textContent = "";
    logEntries = [];
    elLogViewer.textContent = "";
    setSseState("connecting", "connecting");
    renderRepoList();

    const params = new URLSearchParams();
    params.set("repo", String(repoIdx));
    if (issueNum !== null && issueNum !== undefined) {
      params.set("issue", String(issueNum));
    }
    params.set("tail", "200");

    const es = new EventSource("/api/logs/stream?" + params.toString());
    eventSource = es;

    es.onopen = function() {
      if (eventSource !== es) return;
      setSseState("live", "live");
    };
    es.onmessage = function(ev) {
      if (eventSource !== es) return;
      appendLog(ev.data, "line");
    };
    es.addEventListener("meta", function(ev) {
      if (eventSource !== es) return;
      try {
        const meta = JSON.parse(ev.data);
        elLogFile.textContent = meta.file || "";
      } catch (_) {}
    });
    es.addEventListener("switch", function(ev) {
      if (eventSource !== es) return;
      try {
        const meta = JSON.parse(ev.data);
        elLogFile.textContent = meta.file || "";
        appendLog(
          meta.rotated ? "--- log rotated: " + (meta.file || "") + " ---"
                       : "--- switched log file: " + (meta.file || "") + " ---",
          "switch"
        );
      } catch (_) {}
    });
    es.addEventListener("info", function(ev) {
      if (eventSource !== es) return;
      appendLog(ev.data, "info");
    });
    es.addEventListener("end", function() {
      if (eventSource !== es) return;
      es.close();
      eventSource = null;
      setSseState("idle", "");
    });
    es.onerror = function() {
      if (eventSource !== es) return;
      if (es.readyState === EventSource.CLOSED) {
        setSseState("closed", "error");
      } else {
        setSseState("reconnecting", "connecting");
      }
    };
  }

  function renderSummary() {
    if (!snapshot) return;
    const totals = snapshot.totals || {};
    document.getElementById("mode-label").textContent =
      snapshot.mode === "multi"
        ? "multi-repo (" + snapshot.repos.length + ")"
        : "single-repo";
    document.getElementById("v-workers").textContent =
      (totals.active_workers || 0) + "/" + (snapshot.max_total_workers || 0);

    const nd = totals.needs_decision || 0;
    const fl = totals.failed || 0;
    document.getElementById("v-decision").textContent = String(nd);
    document.getElementById("v-failed").textContent = String(fl);
    document.getElementById("m-decision").className = "metric" + (nd > 0 ? " alert-warn" : "");
    document.getElementById("m-failed").className = "metric" + (fl > 0 ? " alert-fail" : "");
    document.getElementById("v-cost").textContent = formatCost(totals.daily_cost_usd);
  }

  function renderRepoList() {
    if (!snapshot) return;
    elRepoList.textContent = "";
    const frag = document.createDocumentFragment();

    for (const repo of snapshot.repos) {
      const group = document.createElement("div");
      group.className = "repo-group";

      const header = document.createElement("div");
      const isRepoSelected = selected && selected.repo === repo.index && selected.issue === null;
      header.className = "repo-header" + (isRepoSelected ? " selected" : "");
      header.title = repo.repo_root + " (click to stream daemon log)";
      header.addEventListener("click", function() {
        connectStream(repo.index, null, repo.name + " · daemon log");
      });

      const nameEl = document.createElement("div");
      nameEl.className = "repo-name";
      nameEl.textContent = repo.name;

      const metaEl = document.createElement("div");
      metaEl.className = "repo-meta";
      const d = repo.daemon || {};
      metaEl.textContent =
        (d.active_workers || 0) + "/" + (d.max_workers || 0) + "w · " +
        (d.runner || "-") + " · " + formatCost(d.daily_cost_usd);

      header.appendChild(nameEl);
      header.appendChild(metaEl);
      group.appendChild(header);

      const list = document.createElement("div");
      list.className = "task-list";

      if (!repo.tasks || repo.tasks.length === 0) {
        const empty = document.createElement("div");
        empty.className = "task-empty";
        empty.textContent = "No tasks recorded yet.";
        list.appendChild(empty);
      } else {
        for (const task of repo.tasks) {
          const row = document.createElement("div");
          const isSelected = selected && selected.repo === repo.index && selected.issue === task.issue_number;
          let rowCls = "task-row";
          if (task.status === "NEEDS_DECISION") rowCls += " row-needs-decision";
          else if (task.status === "FAILED") rowCls += " row-failed";
          if (isSelected) rowCls += " selected";
          row.className = rowCls;
          row.addEventListener("click", function() {
            connectStream(repo.index, task.issue_number, repo.name + " · #" + task.issue_number);
          });

          const top = document.createElement("div");
          top.className = "task-top";

          const idBox = document.createElement("div");
          idBox.className = "task-id";
          if (task.worker_alive) {
            const dot = document.createElement("span");
            dot.className = "alive-dot";
            dot.title = "Worker process alive";
            idBox.appendChild(dot);
          }
          const issueText = document.createElement("span");
          issueText.textContent = "#" + task.issue_number;
          idBox.appendChild(issueText);

          const statusBadge = document.createElement("span");
          statusBadge.className = "badge status-" + task.status;
          statusBadge.textContent = task.status;

          top.appendChild(idBox);
          top.appendChild(statusBadge);
          row.appendChild(top);

          if (task.phase || task.phase_detail) {
            const phaseRow = document.createElement("div");
            phaseRow.className = "task-phase-row";
            if (task.phase) {
              const pBadge = document.createElement("span");
              pBadge.className = "badge phase-" + task.phase;
              pBadge.textContent = task.phase;
              phaseRow.appendChild(pBadge);
            }
            if (task.phase_detail) {
              const pDetail = document.createElement("span");
              pDetail.className = "phase-detail";
              pDetail.textContent = task.phase_detail;
              pDetail.title = task.phase_detail;
              phaseRow.appendChild(pDetail);
            }
            if (task.phase_updated_at) {
              const elapsed = document.createElement("span");
              elapsed.className = "phase-detail";
              elapsed.dataset.phaseTs = String(task.phase_updated_at);
              elapsed.textContent = formatDuration(task.phase_updated_at);
              phaseRow.appendChild(elapsed);
            }
            row.appendChild(phaseRow);
          }

          const foot = document.createElement("div");
          foot.className = "task-foot";

          const leftFoot = document.createElement("span");
          const provider = task.session_provider || (repo.daemon && repo.daemon.runner) || "-";
          let footText = provider;
          if (task.total_turns > 0 || task.total_cost_usd > 0) {
            footText += " · " + formatCost(task.total_cost_usd) + " (" + task.total_turns + "t)";
          }
          leftFoot.textContent = footText;
          foot.appendChild(leftFoot);

          const rightFoot = document.createElement("span");
          if (task.pr_number) {
            if (repo.github_repo) {
              const link = document.createElement("a");
              link.href = "https://github.com/" + repo.github_repo + "/pull/" + task.pr_number;
              link.target = "_blank";
              link.rel = "noopener noreferrer";
              link.textContent = "PR #" + task.pr_number;
              link.addEventListener("click", function(ev) { ev.stopPropagation(); });
              rightFoot.appendChild(link);
            } else {
              rightFoot.textContent = "PR #" + task.pr_number;
            }
          } else if (task.epoch > 1) {
            rightFoot.textContent = "e" + task.epoch;
          }
          foot.appendChild(rightFoot);

          row.appendChild(foot);
          list.appendChild(row);
        }
      }
      group.appendChild(list);

      if (repo.pr_triages && repo.pr_triages.length > 0) {
        const tri = document.createElement("div");
        tri.className = "triage-section";
        const tTitle = document.createElement("div");
        tTitle.className = "triage-title";
        tTitle.textContent = "Recent PR Triages";
        tri.appendChild(tTitle);

        for (const item of repo.pr_triages.slice(0, 5)) {
          const line = document.createElement("div");
          line.className = "triage-item";
          const left = document.createElement("span");
          left.textContent = "PR #" + item.pr_number + " (" + (item.last_triaged_sha || "").slice(0, 7) + ")";
          const right = document.createElement("span");
          right.className = "badge";
          right.textContent = item.verdict;
          line.appendChild(left);
          line.appendChild(right);
          tri.appendChild(line);
        }
        group.appendChild(tri);
      }

      frag.appendChild(group);
    }

    elRepoList.appendChild(frag);
  }

  function autoSelectInitial() {
    if (selected || !snapshot || !snapshot.repos || snapshot.repos.length === 0) return;
    for (const repo of snapshot.repos) {
      if (repo.tasks && repo.tasks.length > 0) {
        const first = repo.tasks[0];
        connectStream(repo.index, first.issue_number, repo.name + " · #" + first.issue_number);
        return;
      }
    }
    const r0 = snapshot.repos[0];
    connectStream(r0.index, null, r0.name + " · daemon log");
  }

  async function fetchSnapshot() {
    if (snapshotInFlight) return;
    snapshotInFlight = true;
    try {
      const resp = await fetch("/api/snapshot", { cache: "no-store" });
      if (!resp.ok) return;
      snapshot = await resp.json();
      renderSummary();
      renderRepoList();
      autoSelectInitial();
    } catch (_) {
      // Keep last known snapshot until server responds again.
    } finally {
      snapshotInFlight = false;
    }
  }

  elLogFilter.addEventListener("input", function() {
    filterText = elLogFilter.value.trim().toLowerCase();
    renderLogsFull();
  });

  elBtnAutoScroll.addEventListener("click", function() {
    autoScroll = !autoScroll;
    elBtnAutoScroll.textContent = "Auto-scroll: " + (autoScroll ? "ON" : "OFF");
    elBtnAutoScroll.classList.toggle("active", autoScroll);
    if (autoScroll) {
      elLogViewer.scrollTop = elLogViewer.scrollHeight;
    }
  });

  elBtnClear.addEventListener("click", function() {
    logEntries = [];
    elLogViewer.textContent = "";
  });

  setInterval(function() {
    const nodes = elRepoList.querySelectorAll("[data-phase-ts]");
    for (let i = 0; i < nodes.length; i++) {
      nodes[i].textContent = formatDuration(nodes[i].dataset.phaseTs);
    }
  }, 1000);

  fetchSnapshot();
  setInterval(fetchSnapshot, 2000);
})();
</script>
</body>
</html>
"""
