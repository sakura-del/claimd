from __future__ import annotations

import io
import logging
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from claimd import cli, daemon
from claimd.config import load_config


def _clean_claimd_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLAIMD_")}
    if extra:
        env.update(extra)
    return env


def _run_cli(argv: list[str], extra_env: dict[str, str] | None = None) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with patch.dict(os.environ, _clean_claimd_env(extra_env), clear=True):
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


class RotatingLogConfigTests(unittest.TestCase):
    def test_defaults_and_toml_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            defaults = load_config(repo, env={})
            self.assertIsNone(defaults.log_file)
            self.assertEqual(defaults.log_max_bytes, 10 * 1024 * 1024)
            self.assertEqual(defaults.log_backup_count, 5)

            (repo / ".claimd.toml").write_text(
                '[daemon]\nlog_file = ".claimd/logs/daemon.log"\n'
                "log_max_bytes = 2048\nlog_backup_count = 3\n",
                encoding="utf-8",
            )
            cfg = load_config(repo, env={})
            self.assertEqual(cfg.log_file, (repo / ".claimd" / "logs" / "daemon.log").resolve())
            self.assertEqual(cfg.log_max_bytes, 2048)
            self.assertEqual(cfg.log_backup_count, 3)

    def test_env_overrides_and_empty_placeholders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            abs_log = (repo / "custom" / "claimd.log").resolve()
            (repo / ".claimd.toml").write_text(
                '[daemon]\nlog_file = "logs/from-toml.log"\nlog_max_bytes = 4096\nlog_backup_count = 2\n',
                encoding="utf-8",
            )
            # Empty env placeholders must not override or crash.
            cfg_empty = load_config(
                repo,
                env={
                    "CLAIMD_LOG_FILE": "",
                    "CLAIMD_LOG_MAX_BYTES": "  ",
                    "CLAIMD_LOG_BACKUP_COUNT": "",
                },
            )
            self.assertEqual(cfg_empty.log_file, (repo / "logs" / "from-toml.log").resolve())
            self.assertEqual(cfg_empty.log_max_bytes, 4096)
            self.assertEqual(cfg_empty.log_backup_count, 2)

            cfg_env = load_config(
                repo,
                env={
                    "CLAIMD_LOG_FILE": str(abs_log),
                    "CLAIMD_LOG_MAX_BYTES": "8192",
                    "CLAIMD_LOG_BACKUP_COUNT": "7",
                },
            )
            self.assertEqual(cfg_env.log_file, abs_log)
            self.assertEqual(cfg_env.log_max_bytes, 8192)
            self.assertEqual(cfg_env.log_backup_count, 7)

    def test_empty_toml_log_file_is_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".claimd.toml").write_text(
                '[daemon]\nlog_file = ""\nlog_max_bytes = -1\nlog_backup_count = -2\n',
                encoding="utf-8",
            )
            cfg = load_config(repo, env={})
            self.assertIsNone(cfg.log_file)
            self.assertEqual(cfg.log_max_bytes, 0)
            self.assertEqual(cfg.log_backup_count, 0)


class RotatingFileHandlerTests(unittest.TestCase):
    def tearDown(self) -> None:
        daemon.close_managed_log_handlers()

    def test_configure_logging_rotates_and_preserves_propagation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            log_path = repo / "nested" / "daemon.log"
            cfg = load_config(
                repo,
                env={
                    "CLAIMD_LOG_FILE": str(log_path),
                    "CLAIMD_LOG_MAX_BYTES": "250",
                    "CLAIMD_LOG_BACKUP_COUNT": "2",
                },
            )
            test_logger = logging.getLogger("claimd.test.rotating")
            test_logger.setLevel(logging.INFO)
            captured: list[str] = []

            class ListHandler(logging.Handler):
                def emit(self, record: logging.LogRecord) -> None:
                    captured.append(self.format(record))

            parent_logger = logging.getLogger("claimd.test")
            list_handler = ListHandler()
            parent_logger.addHandler(list_handler)
            try:
                handler = daemon.configure_logging(cfg, logger=test_logger)
                self.assertIsNotNone(handler)
                # Re-configuring must not attach duplicate managed handlers.
                handler2 = daemon.configure_logging(cfg, logger=test_logger)
                self.assertIsNotNone(handler2)
                managed = [
                    h for h in test_logger.handlers
                    if getattr(h, daemon._MANAGED_HANDLER_ATTR, False)
                ]
                self.assertEqual(len(managed), 1)

                for i in range(15):
                    test_logger.info("tick-%02d %s", i, "x" * 40)

                daemon.close_managed_log_handlers(test_logger)
                self.assertTrue(log_path.is_file())
                self.assertTrue((repo / "nested" / "daemon.log.1").is_file())
                self.assertTrue((repo / "nested" / "daemon.log.2").is_file())
                self.assertFalse((repo / "nested" / "daemon.log.3").exists())
                # Propagation to parent/root (stderr) remains intact.
                self.assertEqual(len(captured), 15)
            finally:
                parent_logger.removeHandler(list_handler)
                daemon.close_managed_log_handlers(test_logger)

    def test_housekeeping_preserves_active_daemon_log_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            cfg = load_config(
                repo,
                env={
                    "CLAIMD_LOG_FILE": ".claimd/logs/daemon.log",
                    "CLAIMD_LOG_RETENTION_DAYS": "1",
                },
            )
            cfg.ensure_dirs()
            assert cfg.log_file is not None
            cfg.log_file.write_text("daemon line\n", encoding="utf-8")
            expired_worker = cfg.logs_dir / "issue-9-e1-fix.log"
            expired_worker.write_text("old worker\n", encoding="utf-8")
            old_ts = time.time() - 5 * 86400
            os.utime(cfg.log_file, (old_ts, old_ts))
            os.utime(expired_worker, (old_ts, old_ts))

            with patch.object(daemon, "run_cmd"):
                daemon.scan_housekeeping(cfg, dry_run=False)

            self.assertTrue(cfg.log_file.exists(), "Active daemon log file must not be deleted")
            self.assertFalse(expired_worker.exists(), "Expired worker log should be cleaned up")

    def test_command_run_writes_to_configured_log_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            log_path = repo / ".claimd" / "logs" / "daemon.log"
            (repo / ".claimd.toml").write_text(
                '[daemon]\nlog_file = ".claimd/logs/daemon.log"\n',
                encoding="utf-8",
            )

            def fake_tick(_cfg, _store, dry_run=False):
                daemon.log.info("tick-executed dry_run=%s", dry_run)

            with patch.object(daemon, "run_tick", side_effect=fake_tick):
                code, _out, _err = _run_cli(["-C", str(repo), "run", "--dry-run"])
            self.assertEqual(code, 0)
            self.assertTrue(log_path.is_file())
            self.assertIn("tick-executed dry_run=True", log_path.read_text(encoding="utf-8"))


class LogsCommandTests(unittest.TestCase):
    def test_daemon_logs_unconfigured_returns_actionable_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            code, out, err = _run_cli(["-C", str(repo), "logs"])
            self.assertEqual(code, 1)
            self.assertEqual(out, "")
            self.assertIn("log_file", err)
            self.assertIn("--issue", err)

    def test_daemon_logs_missing_file_returns_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".claimd.toml").write_text(
                '[daemon]\nlog_file = ".claimd/logs/daemon.log"\n',
                encoding="utf-8",
            )
            code, out, err = _run_cli(["-C", str(repo), "logs"])
            self.assertEqual(code, 1)
            self.assertEqual(out, "")
            self.assertIn("does not exist", err)

    def test_daemon_logs_tail_and_large_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".claimd.toml").write_text(
                '[daemon]\nlog_file = ".claimd/logs/daemon.log"\n',
                encoding="utf-8",
            )
            log_path = repo / ".claimd" / "logs" / "daemon.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            # Exceed the 8192-byte chunk size to exercise backward chunk scanning.
            lines = [f"line-{i:04d} " + ("a" * 40) + "\r\n" for i in range(400)]
            log_path.write_bytes("".join(lines).encode("utf-8"))

            code, out, err = _run_cli(["-C", str(repo), "logs", "--tail", "5"])
            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            out_lines = out.splitlines()
            self.assertEqual(len(out_lines), 5)
            self.assertTrue(out_lines[0].startswith("line-0395 "))
            self.assertTrue(out_lines[-1].startswith("line-0399 "))
            self.assertNotIn("\r", out)

            # Default tail is 100.
            code, out_default, _ = _run_cli(["-C", str(repo), "logs"])
            self.assertEqual(code, 0)
            self.assertEqual(len(out_default.splitlines()), 100)
            self.assertTrue(out_default.splitlines()[0].startswith("line-0300 "))

            # --tail 0 prints nothing and succeeds.
            code, out_zero, _ = _run_cli(["-C", str(repo), "logs", "--tail", "0"])
            self.assertEqual(code, 0)
            self.assertEqual(out_zero, "")

    def test_issue_logs_picks_latest_and_does_not_prefix_collide(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            logs_dir = repo / ".claimd" / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            other = logs_dir / "issue-42-e1-fix.log"
            other.write_text("issue 42 log\n", encoding="utf-8")
            e1 = logs_dir / "issue-4-e1-fix.log"
            e1.write_text("epoch 1 line\n", encoding="utf-8")
            e2 = logs_dir / "issue-4-e2-fix.log"
            e2.write_text("epoch 2 line A\nepoch 2 line B\n", encoding="utf-8")
            ts = time.time()
            os.utime(e1, (ts - 10, ts - 10))
            os.utime(e2, (ts, ts))

            code, out, err = _run_cli(["-C", str(repo), "logs", "--issue", "4", "--tail", "1"])
            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            self.assertEqual(out, "epoch 2 line B\n")

            code_missing, _out_m, err_m = _run_cli(["-C", str(repo), "logs", "--issue", "999"])
            self.assertEqual(code_missing, 1)
            self.assertIn("#999", err_m)

    def test_invalid_arguments_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            code1, _, err1 = _run_cli(["-C", str(repo), "logs", "--tail", "-5"])
            self.assertEqual(code1, 2)
            self.assertIn("--tail", err1)

            code2, _, err2 = _run_cli(["-C", str(repo), "logs", "--issue", "0"])
            self.assertEqual(code2, 2)
            self.assertIn("--issue", err2)

    def test_follow_streams_appends_and_survives_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "daemon.log"
            log_path.write_text("init-1\ninit-2\n", encoding="utf-8")

            buf = io.StringIO()
            stop = threading.Event()
            results: list[int] = []

            def runner() -> None:
                rc = cli._stream_logs(
                    lambda: log_path,
                    tail=1,
                    follow=True,
                    out=buf,
                    poll_interval=0.02,
                    stop_event=stop,
                )
                results.append(rc)

            t = threading.Thread(target=runner, daemon=True)
            t.start()
            try:
                # Wait for initial tail.
                deadline = time.time() + 2.0
                while "init-2\n" not in buf.getvalue() and time.time() < deadline:
                    time.sleep(0.01)
                self.assertEqual(buf.getvalue(), "init-2\n")

                # Append a line.
                with log_path.open("a", encoding="utf-8") as fh:
                    fh.write("appended-1\n")
                deadline = time.time() + 2.0
                while "appended-1\n" not in buf.getvalue() and time.time() < deadline:
                    time.sleep(0.01)
                self.assertIn("appended-1\n", buf.getvalue())

                # Simulate RotatingFileHandler rollover (rename + recreate smaller file).
                backup = Path(tmp) / "daemon.log.1"
                log_path.replace(backup)
                log_path.write_text("rotated-1\n", encoding="utf-8")
                deadline = time.time() + 2.0
                while "rotated-1\n" not in buf.getvalue() and time.time() < deadline:
                    time.sleep(0.01)
                self.assertIn("rotated-1\n", buf.getvalue())
            finally:
                stop.set()
                t.join(timeout=2.0)

            self.assertEqual(results, [0])

    def test_follow_waits_for_file_creation_and_switches_issue_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp) / "logs"
            logs_dir.mkdir()
            buf = io.StringIO()
            stop = threading.Event()
            results: list[int] = []

            def runner() -> None:
                rc = cli._stream_logs(
                    lambda: cli._find_latest_issue_log(logs_dir, 7),
                    tail=10,
                    follow=True,
                    out=buf,
                    poll_interval=0.02,
                    stop_event=stop,
                )
                results.append(rc)

            t = threading.Thread(target=runner, daemon=True)
            t.start()
            try:
                time.sleep(0.05)
                log1 = logs_dir / "issue-7-e1-fix.log"
                log1.write_text("first-epoch\n", encoding="utf-8")
                deadline = time.time() + 2.0
                while "first-epoch\n" not in buf.getvalue() and time.time() < deadline:
                    time.sleep(0.01)
                self.assertIn("first-epoch\n", buf.getvalue())

                log2 = logs_dir / "issue-7-e2-fix.log"
                log2.write_text("second-epoch\n", encoding="utf-8")
                # Ensure newer mtime even on coarse filesystems.
                future = time.time() + 2
                os.utime(log2, (future, future))
                deadline = time.time() + 2.0
                while "second-epoch\n" not in buf.getvalue() and time.time() < deadline:
                    time.sleep(0.01)
                self.assertIn("second-epoch\n", buf.getvalue())
            finally:
                stop.set()
                t.join(timeout=2.0)

            self.assertEqual(results, [0])

    def test_follow_keyboard_interrupt_exits_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "daemon.log"
            log_path.write_text("hello\n", encoding="utf-8")
            buf = io.StringIO()
            with patch("claimd.cli.time.sleep", side_effect=KeyboardInterrupt):
                rc = cli._stream_logs(lambda: log_path, tail=10, follow=True, out=buf)
            self.assertEqual(rc, 0)
            self.assertEqual(buf.getvalue(), "hello\n")


if __name__ == "__main__":
    unittest.main()
