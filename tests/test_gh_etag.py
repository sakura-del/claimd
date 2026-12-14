from __future__ import annotations

import json
import subprocess
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from claimd import gh_client


class _FakeResponse:
    def __init__(self, status: int, payload=None, etag: str = "") -> None:
        self.status = status
        self._body = b"" if payload is None else json.dumps(payload).encode("utf-8")
        self.headers = {"ETag": etag} if etag else {}

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _gh_result(stdout: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["gh"], returncode=0, stdout=stdout, stderr="")


_REST_ISSUES = [
    {
        "number": 7,
        "title": "fix: bug",
        "body": "body",
        "labels": [{"name": "status:claim-ready"}],
        "assignees": [{"login": "sakura-del"}],
        "created_at": "2026-12-14T00:00:00Z",
    }
]


class EtagPollingTests(unittest.TestCase):
    def setUp(self) -> None:
        gh_client.reset_http_cache()

    def _patched(self, urlopen):
        return (
            patch.object(gh_client, "_gh_token", return_value="tok"),
            patch.object(gh_client, "_repo_slug", return_value=("owner", "repo")),
            patch.object(gh_client.urllib.request, "urlopen", urlopen),
        )

    def test_200_populates_cache_and_304_reuses_payload(self) -> None:
        urlopen = MagicMock(
            side_effect=[_FakeResponse(200, _REST_ISSUES, etag='"etag-1"'), _FakeResponse(304)]
        )
        token, slug, call = self._patched(urlopen)
        with token, slug, call:
            first = gh_client.list_claim_ready_issues(Path("repo"))
            second = gh_client.list_claim_ready_issues(Path("repo"))

        self.assertEqual([item["number"] for item in first], [7])
        self.assertEqual(first, second)
        self.assertEqual(urlopen.call_count, 2)
        second_request = urlopen.call_args_list[1].args[0]
        self.assertEqual(second_request.headers.get("If-none-match"), '"etag-1"')
        self.assertEqual(urlopen.call_args_list[1].kwargs["timeout"], 15)

    def test_304_http_error_returns_cached_payload(self) -> None:
        error_304 = urllib.error.HTTPError("https://api.github.com/x", 304, "Not Modified", None, None)
        urlopen = MagicMock(
            side_effect=[_FakeResponse(200, _REST_ISSUES, etag='"etag-2"'), error_304]
        )
        token, slug, call = self._patched(urlopen)
        with token, slug, call:
            gh_client.list_claim_ready_issues(Path("repo"))
            cached = gh_client.list_claim_ready_issues(Path("repo"))

        self.assertEqual([item["number"] for item in cached], [7])

    def test_missing_token_falls_back_to_gh(self) -> None:
        urlopen = MagicMock()
        with patch.object(gh_client, "_gh_token", return_value=""), \
                patch.object(gh_client.urllib.request, "urlopen", urlopen), \
                patch.object(gh_client, "run_gh", return_value=_gh_result(json.dumps(_REST_ISSUES))):
            items = gh_client.list_claim_ready_issues(Path("repo"))

        self.assertEqual([item["number"] for item in items], [7])
        urlopen.assert_not_called()

    def test_rest_500_falls_back_to_gh(self) -> None:
        error_500 = urllib.error.HTTPError("https://api.github.com/x", 500, "boom", None, None)
        urlopen = MagicMock(side_effect=error_500)
        token, slug, call = self._patched(urlopen)
        with token, slug, call, \
                patch.object(gh_client, "run_gh", return_value=_gh_result(json.dumps(_REST_ISSUES))):
            items = gh_client.list_claim_ready_issues(Path("repo"))

        self.assertEqual([item["number"] for item in items], [7])

    def test_ci_failure_runs_are_mapped_from_rest(self) -> None:
        payload = {
            "workflow_runs": [
                {
                    "id": 11,
                    "name": "CI",
                    "head_sha": "abc123",
                    "html_url": "https://example.invalid/run",
                    "created_at": "2026-12-14T00:00:00Z",
                }
            ]
        }
        urlopen = MagicMock(side_effect=[_FakeResponse(200, payload, etag='"e"')])
        token, slug, call = self._patched(urlopen)
        with token, slug, call:
            runs = gh_client.list_failed_base_runs(Path("repo"))

        self.assertEqual(
            runs,
            [
                {
                    "databaseId": 11,
                    "workflowName": "CI",
                    "headSha": "abc123",
                    "url": "https://example.invalid/run",
                    "createdAt": "2026-12-14T00:00:00Z",
                }
            ],
        )

    def test_ci_issue_count_cached(self) -> None:
        urlopen = MagicMock(
            side_effect=[_FakeResponse(200, _REST_ISSUES, etag='"e"'), _FakeResponse(304)]
        )
        token, slug, call = self._patched(urlopen)
        with token, slug, call:
            first = gh_client.count_open_ci_issues(Path("repo"))
            second = gh_client.count_open_ci_issues(Path("repo"))

        self.assertEqual((first, second), (1, 1))
        self.assertEqual(urlopen.call_count, 2)


if __name__ == "__main__":
    unittest.main()
