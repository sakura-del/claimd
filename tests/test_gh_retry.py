from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from claimd import gh_client as gh


def _cp(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["gh"], returncode=returncode, stdout=stdout, stderr=stderr
    )


class GhRetryPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_retry_safe_policy_matrix(self) -> None:
        retry_safe = [
            ["auth", "token"],
            ["repo", "view", "--json", "owner,name"],
            ["issue", "view", "1"],
            ["issue", "list", "--state", "open"],
            ["pr", "view", "1", "--json", "state"],
            ["pr", "list", "--head", "x"],
            ["pr", "diff", "1"],
            ["run", "view", "1", "--log-failed"],
            ["run", "list", "--branch", "dev"],
            ["issue", "edit", "1", "--add-assignee", "bot"],
            ["pr", "edit", "1", "--add-reviewer", "alice"],
            ["pr", "ready", "1"],
            ["label", "create", "bug", "--force"],
            ["api", "user", "--jq", ".login"],
            ["api", "graphql", "-f", "query=query { viewer { login } }"],
            [
                "api",
                "repos/{owner}/{repo}/pulls/1/files?per_page=100",
                "--paginate",
            ],
        ]
        no_retry = [
            ["issue", "comment", "1", "--body", "x"],
            ["pr", "comment", "1", "--body", "x"],
            ["issue", "create", "--title", "x"],
            ["pr", "create", "--title", "x"],
            ["label", "create", "bug"],
            ["api", "graphql", "-f", "query=mutation { addComment { id } }"],
            ["api", "repos/{owner}/{repo}/pulls/1"],
            ["status"],
            [],
        ]
        for args in retry_safe:
            with self.subTest(retry=True, args=args):
                self.assertTrue(gh._gh_args_retry_safe(args))
        for args in no_retry:
            with self.subTest(retry=False, args=args):
                self.assertFalse(gh._gh_args_retry_safe(args))

    def test_transient_readonly_retries_with_1s_2s_backoff_then_succeeds(self) -> None:
        results = [
            _cp(1, "", "net/http: TLS handshake timeout"),
            _cp(1, "", "unexpected EOF"),
            _cp(0, "ok\n", ""),
        ]
        with patch.object(gh.subprocess, "run", side_effect=results) as run, patch.object(
            gh.time, "sleep"
        ) as sleep, self.assertLogs("claimd.gh_client", level="WARNING") as logs:
            res = gh.run_gh(["pr", "view", "5"], cwd=self.root)
        self.assertEqual(res.stdout, "ok\n")
        self.assertEqual(run.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1.0, 2.0])
        self.assertEqual(
            run.call_args_list[0].args[0], ["gh", "pr", "view", "5"]
        )
        self.assertFalse(run.call_args_list[0].kwargs["check"])
        self.assertEqual(run.call_args_list[0].kwargs["timeout"], None)
        output = "\n".join(logs.output)
        self.assertIn("attempt 1/3", output)
        self.assertIn("retrying in 1.0s", output)
        self.assertIn("attempt 2/3", output)
        self.assertIn("retrying in 2.0s", output)

    def test_transient_exhaustion_logs_redacted_error_and_returns_when_check_false(self) -> None:
        failure = _cp(
            1,
            "",
            "Authorization: Bearer supersecret1234567890 "
            "token=ghp_abcdefghijklmnopqrstuvwxyz: net/http: TLS handshake timeout",
        )
        with patch.object(
            gh.subprocess, "run", return_value=failure
        ) as run, patch.object(gh.time, "sleep") as sleep, self.assertLogs(
            "claimd.gh_client", level="WARNING"
        ) as warnings:
            res = gh.run_gh(["run", "view", "9", "--log-failed"], cwd=self.root, check=False)
        self.assertEqual(res.returncode, 1)
        self.assertEqual(run.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1.0, 2.0])
        output = "\n".join(warnings.output)
        self.assertIn("failed after 3 attempts", output)
        self.assertIn("TLS handshake timeout", output)
        self.assertNotIn("supersecret1234567890", output)
        self.assertNotIn("ghp_abcdefghijklmnopqrstuvwxyz", output)
        self.assertIn("<redacted>", output)

    def test_transient_exhaustion_raises_when_check_true(self) -> None:
        failure = _cp(1, "", "connection reset by peer")
        with patch.object(
            gh.subprocess, "run", return_value=failure
        ) as run, patch.object(gh.time, "sleep") as sleep, self.assertLogs(
            "claimd.gh_client", level="WARNING"
        ):
            with self.assertRaises(subprocess.CalledProcessError) as ctx:
                gh.run_gh(["pr", "view", "5"], cwd=self.root)
        self.assertEqual(ctx.exception.returncode, 1)
        self.assertEqual(run.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1.0, 2.0])

    def test_non_transient_error_is_not_retried(self) -> None:
        with patch.object(
            gh.subprocess, "run", return_value=_cp(1, "", "HTTP 404: Not Found")
        ) as run, patch.object(gh.time, "sleep") as sleep, self.assertLogs(
            "claimd.gh_client", level="WARNING"
        ) as logs:
            with self.assertRaises(subprocess.CalledProcessError):
                gh.run_gh(["pr", "view", "5"], cwd=self.root)
        self.assertEqual(run.call_count, 1)
        sleep.assert_not_called()
        self.assertTrue(any("non-retryable" in line for line in logs.output))

    def test_non_idempotent_writes_never_retry(self) -> None:
        for args in (
            ["issue", "comment", "1", "--body", "x"],
            ["pr", "comment", "1", "--body", "x"],
            ["issue", "create", "--title", "x"],
            ["pr", "create", "--title", "x"],
        ):
            with self.subTest(args=args), patch.object(
                gh.subprocess,
                "run",
                return_value=_cp(1, "", "net/http: TLS handshake timeout"),
            ) as run, patch.object(gh.time, "sleep") as sleep:
                res = gh.run_gh(args, cwd=self.root, check=False)
            self.assertEqual(res.returncode, 1)
            self.assertEqual(run.call_count, 1)
            sleep.assert_not_called()

    def test_idempotent_write_retries_transient_failure(self) -> None:
        results = [_cp(1, "", "connection reset by peer"), _cp(0, "ok\n", "")]
        with patch.object(gh.subprocess, "run", side_effect=results) as run, patch.object(
            gh.time, "sleep"
        ) as sleep, self.assertLogs("claimd.gh_client", level="WARNING"):
            res = gh.run_gh(["pr", "ready", "12"], cwd=self.root, check=False)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(run.call_count, 2)
        sleep.assert_called_once_with(1.0)

    def test_timeout_is_retried_and_final_timeout_returns_124_when_check_false(self) -> None:
        timeout = subprocess.TimeoutExpired(cmd=["gh", "run", "view", "5"], timeout=60)
        with patch.object(
            gh.subprocess, "run", side_effect=[timeout, _cp(0, "ok\n", "")]
        ) as run, patch.object(gh.time, "sleep") as sleep, self.assertLogs(
            "claimd.gh_client", level="WARNING"
        ):
            res = gh.run_gh(
                ["run", "view", "5"], cwd=self.root, check=False, timeout_sec=60
            )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(run.call_count, 2)
        sleep.assert_called_once_with(1.0)
        self.assertEqual(run.call_args.kwargs["timeout"], 60)

        with patch.object(
            gh.subprocess, "run", side_effect=subprocess.TimeoutExpired(cmd=["gh"], timeout=60)
        ) as run, patch.object(gh.time, "sleep") as sleep, self.assertLogs(
            "claimd.gh_client", level="WARNING"
        ):
            exhausted = gh.run_gh(
                ["run", "view", "5"], cwd=self.root, check=False, timeout_sec=60
            )
        self.assertEqual(run.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1.0, 2.0])
        self.assertEqual(exhausted.returncode, 124)
        self.assertIn("command timed out after 60s", exhausted.stderr)

        with patch.object(
            gh.subprocess, "run", side_effect=subprocess.TimeoutExpired(cmd=["gh"], timeout=60)
        ), patch.object(gh.time, "sleep"), self.assertLogs(
            "claimd.gh_client", level="WARNING"
        ):
            with self.assertRaises(subprocess.CalledProcessError) as ctx:
                gh.run_gh(
                    ["run", "view", "5"], cwd=self.root, check=True, timeout_sec=60
                )
        self.assertEqual(ctx.exception.returncode, 124)


class FailedLogResultTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_fetch_failed_run_tail_rejects_nonzero_stderr_as_tail(self) -> None:
        with patch.object(
            gh,
            "run_gh",
            return_value=_cp(1, "", "net/http: TLS handshake timeout"),
        ) as run:
            result = gh.fetch_failed_run_tail(self.root, 123)
        self.assertFalse(result.ok)
        self.assertEqual(result.fingerprint, "")
        self.assertEqual(result.tail, "")
        self.assertIn("TLS handshake timeout", result.error)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][:3], ["run", "view", "123"])
        self.assertFalse(run.call_args.kwargs["check"])
        self.assertEqual(run.call_args.kwargs["timeout_sec"], 60.0)

    def test_fetch_failed_run_tail_rejects_empty_stdout(self) -> None:
        with patch.object(gh, "run_gh", return_value=_cp(0, " \n\t", "")):
            result = gh.fetch_failed_run_tail(self.root, 124)
        self.assertFalse(result.ok)
        self.assertEqual(result.tail, "")
        self.assertEqual(result.fingerprint, "")
        self.assertIn("no failure log output", result.error)

    def test_fetch_failed_run_tail_success_returns_fingerprint_and_tail(self) -> None:
        raw = "2026-12-16T07:03:11Z Step one 0xdeadbeef\nAssertionError: boom\n"
        with patch.object(gh, "run_gh", return_value=_cp(0, raw, "")):
            result = gh.fetch_failed_run_tail(self.root, 125)
        self.assertTrue(result.ok)
        self.assertEqual(len(result.fingerprint), 12)
        self.assertIn("AssertionError: boom", result.tail)
        self.assertEqual(result.error, "")

    def test_fetch_failed_check_logs_missing_run_id_is_unavailable(self) -> None:
        failed = [{"name": "external", "url": "https://example.invalid/check"}]
        with patch.object(gh, "fetch_failed_run_tail") as fetch:
            result = gh.fetch_failed_check_logs(self.root, failed)
        fetch.assert_not_called()
        self.assertFalse(result.ok)
        self.assertEqual(result.markdown, "")
        self.assertIn("external", result.errors[0])
        self.assertIn("no GitHub Actions run id", result.errors[0])

    def test_fetch_failed_check_logs_any_unavailable_makes_whole_result_unavailable(self) -> None:
        failed = [
            {"name": "ci1", "url": "https://github.com/o/r/actions/runs/111/job/1"},
            {"name": "ci2", "url": "https://github.com/o/r/actions/runs/222/job/2"},
        ]
        with patch.object(
            gh,
            "fetch_failed_run_tail",
            side_effect=[
                gh.FailedRunLog(ok=True, fingerprint="fp1", tail="first log"),
                gh.FailedRunLog(ok=False, error="TLS handshake timeout"),
            ],
        ) as fetch:
            result = gh.fetch_failed_check_logs(self.root, failed)
        self.assertEqual(fetch.call_count, 2)
        self.assertFalse(result.ok)
        self.assertEqual(result.markdown, "")
        self.assertIn("ci2", result.errors[0])
        self.assertIn("run 222", result.errors[0])
        self.assertIn("TLS handshake timeout", result.errors[0])
        self.assertNotIn("first log", result.markdown)

    def test_fetch_failed_check_logs_all_success_and_same_run_deduped(self) -> None:
        failed = [
            {"name": "ci1", "url": "https://github.com/o/r/actions/runs/111/job/1"},
            {"name": "ci1", "url": "https://github.com/o/r/actions/runs/111/job/2"},
            {"name": "ci2", "url": "https://github.com/o/r/actions/runs/222/job/3"},
        ]
        with patch.object(
            gh,
            "fetch_failed_run_tail",
            side_effect=[
                gh.FailedRunLog(ok=True, fingerprint="fp1", tail="first log"),
                gh.FailedRunLog(ok=True, fingerprint="fp2", tail="second log"),
            ],
        ) as fetch:
            result = gh.fetch_failed_check_logs(self.root, failed)
        self.assertEqual(fetch.call_count, 2)
        self.assertTrue(result.ok)
        self.assertEqual(result.errors, ())
        self.assertIn("first log", result.markdown)
        self.assertIn("second log", result.markdown)
        self.assertIn("### Failed Check `ci1`\nURL:", result.markdown)
        self.assertIn("### Failed Check `ci2` (Run 222)", result.markdown)


if __name__ == "__main__":
    unittest.main()
