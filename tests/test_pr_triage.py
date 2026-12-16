from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from claimd import daemon, gh_client, triage
from claimd.config import load_config
from claimd.db import TaskStore


def _pr(number: int, sha: str, **overrides: object) -> dict[str, object]:
    item: dict[str, object] = {
        "number": number,
        "title": "Fix flaky release workflow",
        "head_sha": sha,
        "head_ref": "fix/flaky-release",
        "base_ref": "main",
        "draft": False,
        "author": "alice",
        "labels": [],
    }
    item.update(overrides)
    return item


def _runner_result(summary: str, cost: float = 0.01, turns: int = 2) -> SimpleNamespace:
    return SimpleNamespace(session_id=None, summary=summary, cost_usd=cost, num_turns=turns)


class PrTriageTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = load_config(self.root, env={})
        self.cfg.ensure_dirs()
        object.__setattr__(self.cfg, "triage_enabled", True)
        self.store = TaskStore(self.cfg.db_path)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    # 1. 默认关闭零影响
    def test_disabled_triage_makes_no_api_calls(self) -> None:
        object.__setattr__(self.cfg, "triage_enabled", False)
        with patch.object(daemon, "list_open_prs") as listing, patch.object(
            daemon, "run_pr_triage"
        ) as runner:
            daemon.scan_pr_triage(self.cfg, self.store)
        listing.assert_not_called()
        runner.assert_not_called()

    # 2. 同一 SHA 幂等；新 SHA 自动重审
    def test_same_sha_is_skipped_and_new_sha_retriggers(self) -> None:
        calls: list[dict[str, object]] = []

        def fake_triage(cfg, store, pr, **_kwargs):
            calls.append(pr)
            store.record_pr_triage(int(pr["number"]), str(pr["head_sha"]), "MERGE_READY", [], 0.01, 3)
            return {"verdict": "MERGE_READY", "cost_usd": 0.01, "num_turns": 3}

        with patch.object(daemon, "list_open_prs", return_value=[_pr(7, "a" * 40)]), patch.object(
            daemon, "inspect_pr_status", return_value={"checks_pending": False, "failed_checks": []}
        ), patch.object(daemon, "run_pr_triage", side_effect=fake_triage):
            daemon.scan_pr_triage(self.cfg, self.store)
            daemon.scan_pr_triage(self.cfg, self.store)  # same SHA -> skip
            with patch.object(daemon, "list_open_prs", return_value=[_pr(7, "b" * 40)]):
                daemon.scan_pr_triage(self.cfg, self.store)  # new SHA -> re-triage
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["head_sha"], "b" * 40)

    # 3. 硬门禁防 Prompt Injection：LLM 说 MERGE_READY 也必须降级
    def test_hard_gate_downgrades_merge_ready(self) -> None:
        summary = "VERDICT: MERGE_READY\n\n### Value\n- looks fine\n"
        with patch.object(
            triage, "get_pr_files", return_value=[{"filename": ".github/workflows/ci.yml"}]
        ), patch.object(triage, "get_pr_diff", return_value=""), patch.object(
            triage, "create_runner", return_value=SimpleNamespace(invoke=lambda *a, **k: _runner_result(summary))
        ), patch.object(triage, "build_headless_env", return_value={}), patch.object(
            triage, "post_pr_comment"
        ) as comment, patch.object(triage, "set_pr_triage_label") as label:
            result = triage.run_pr_triage(self.cfg, self.store, _pr(9, "c" * 40))
        self.assertEqual(result["verdict"], "NEEDS_DECISION")
        self.assertIn("ci_protected_path", result["hard_flags"])
        body = comment.call_args.args[2]
        self.assertIn("[Hard Gate Override]", body)
        label.assert_called_once()
        self.assertEqual(label.call_args.args[2], "NEEDS_DECISION")

    def test_claimd_toml_hard_flag_downgrades_merge_ready(self) -> None:
        object.__setattr__(self.cfg, "ci_protected_paths", [".ci/"])
        object.__setattr__(self.cfg, "protected_paths", ["specs/"])
        flags = triage.collect_hard_flags(self.cfg, [{"filename": ".claimd.toml"}])
        self.assertEqual(flags, ["claimd_config"])
        self.assertEqual(triage.enforced_verdict("MERGE_READY", flags), "NEEDS_DECISION")

        summary = "VERDICT: MERGE_READY\n\n### Value\n- config tweak\n"
        with patch.object(
            triage, "get_pr_files", return_value=[{"filename": ".claimd.toml"}]
        ), patch.object(triage, "get_pr_diff", return_value=""), patch.object(
            triage,
            "create_runner",
            return_value=SimpleNamespace(invoke=lambda *a, **k: _runner_result(summary)),
        ), patch.object(triage, "build_headless_env", return_value={}), patch.object(
            triage, "post_pr_comment"
        ) as comment, patch.object(triage, "set_pr_triage_label") as label:
            result = triage.run_pr_triage(self.cfg, self.store, _pr(14, "m" * 40))
        self.assertEqual(result["verdict"], "NEEDS_DECISION")
        self.assertIn("claimd_config", result["hard_flags"])
        body = comment.call_args.args[2]
        self.assertIn("[Hard Gate Override]", body)
        self.assertIn("`claimd_config`", body)
        label.assert_called_once()
        self.assertEqual(label.call_args.args[2], "NEEDS_DECISION")

    def test_nested_claimd_toml_does_not_trigger_claimd_config_flag(self) -> None:
        flags = triage.collect_hard_flags(self.cfg, [{"filename": "examples/.claimd.toml"}])
        self.assertNotIn("claimd_config", flags)
        self.assertEqual(flags, [])
        self.assertEqual(triage.enforced_verdict("MERGE_READY", flags), "MERGE_READY")

    def test_renamed_claimd_toml_still_triggers_hard_flag(self) -> None:
        flags = triage.collect_hard_flags(
            self.cfg,
            [{"filename": "saved-config.toml", "previous_filename": ".claimd.toml"}],
        )
        self.assertIn("claimd_config", flags)
        self.assertEqual(triage.enforced_verdict("MERGE_READY", flags), "NEEDS_DECISION")

    def test_renamed_ci_workflow_still_triggers_hard_flag(self) -> None:
        flags = triage.collect_hard_flags(
            self.cfg,
            [{"filename": "ci-disabled.yml", "previous_filename": ".github/workflows/ci.yml"}],
        )
        self.assertIn("ci_protected_path", flags)

    def test_get_pr_files_preserves_previous_filename(self) -> None:
        payload = [
            {
                "filename": "saved-config.toml",
                "previous_filename": ".claimd.toml",
                "status": "renamed",
                "additions": 0,
                "deletions": 0,
                "changes": 0,
            }
        ]
        with patch.object(gh_client, "_repo_slug", return_value=("o", "r")), patch.object(
            gh_client, "_rest_get", return_value=payload
        ):
            files = gh_client.get_pr_files(self.root, 50)
        self.assertEqual(files[0]["previous_filename"], ".claimd.toml")

    def test_get_pr_files_gh_api_fallback_preserves_previous_filename(self) -> None:
        payload = [
            {
                "filename": "saved-config.toml",
                "previous_filename": ".claimd.toml",
                "status": "renamed",
                "additions": 0,
                "deletions": 0,
                "changes": 0,
            }
        ]
        import json as _json

        fake = SimpleNamespace(returncode=0, stdout=_json.dumps(payload))
        with patch.object(gh_client, "_repo_slug", return_value=None), patch.object(
            gh_client, "run_gh", return_value=fake
        ):
            files = gh_client.get_pr_files(self.root, 50)
        self.assertEqual(files[0]["previous_filename"], ".claimd.toml")

    # 4. 超长 diff 截断并封顶
    def test_truncated_diff_forces_needs_decision(self) -> None:
        object.__setattr__(self.cfg, "triage_max_diff_chars", 100)
        summary = "VERDICT: MERGE_READY\n"
        with patch.object(
            triage, "get_pr_files", return_value=[{"filename": "src/x.py"}]
        ), patch.object(triage, "get_pr_diff", return_value="x" * 101), patch.object(
            triage, "create_runner", return_value=SimpleNamespace(invoke=lambda *a, **k: _runner_result(summary))
        ), patch.object(triage, "build_headless_env", return_value={}), patch.object(
            triage, "post_pr_comment"
        ), patch.object(triage, "set_pr_triage_label"):
            result = triage.run_pr_triage(self.cfg, self.store, _pr(10, "d" * 40))
        self.assertEqual(result["verdict"], "NEEDS_DECISION")
        self.assertIn("diff_truncated", result["hard_flags"])

    # 5. scope / draft / triage:skip 过滤
    def test_scope_filters_and_skip_labels(self) -> None:
        object.__setattr__(self.cfg, "triage_scope", "external")
        object.__setattr__(self.cfg, "bot_github_login", "claimd-bot")
        prs = [
            _pr(1, "e" * 40, author="claimd-bot"),
            _pr(2, "f" * 40, head_ref="agent/issue-2"),
            _pr(3, "g" * 40, draft=True),
            _pr(4, "h" * 40, labels=["triage:skip"]),
            _pr(5, "i" * 40, author="alice"),
        ]
        with patch.object(daemon, "list_open_prs", return_value=prs), patch.object(
            daemon, "inspect_pr_status", return_value={"checks_pending": False, "failed_checks": []}
        ), patch.object(daemon, "run_pr_triage") as runner:
            runner.return_value = {"verdict": "LOW_VALUE", "cost_usd": 0.0, "num_turns": 0}
            daemon.scan_pr_triage(self.cfg, self.store)
        self.assertEqual(runner.call_count, 1)
        self.assertEqual(runner.call_args.args[2]["number"], 5)

    # 6. CI 未全绿与日预算熔断都会跳过
    def test_ci_gate_and_daily_budget(self) -> None:
        with patch.object(daemon, "list_open_prs", return_value=[_pr(6, "j" * 40)]), patch.object(
            daemon, "inspect_pr_status", return_value={"checks_pending": True, "failed_checks": []}
        ), patch.object(daemon, "run_pr_triage") as runner:
            daemon.scan_pr_triage(self.cfg, self.store)
        runner.assert_not_called()

        object.__setattr__(self.cfg, "max_daily_cost_usd", 1.0)
        self.store.add_task_usage(-99, 2.0, 1)
        with patch.object(daemon, "list_open_prs") as listing, patch.object(
            daemon, "inspect_pr_status", return_value={"checks_pending": False, "failed_checks": []}
        ), patch.object(daemon, "run_pr_triage") as runner:
            daemon.scan_pr_triage(self.cfg, self.store)
        listing.assert_not_called()
        runner.assert_not_called()

    # 7. 静默分流：低价值不打扰维护者，merge-ready 才 cc
    def test_notify_routing(self) -> None:
        cases = {
            "VERDICT: LOW_VALUE\n": (False, "triage:low-value"),
            "VERDICT: NEEDS_FIXES\n": (False, "triage:needs-fixes"),
            "VERDICT: MERGE_READY\n": (True, "triage:merge-ready"),
        }
        object.__setattr__(self.cfg, "maintainers", ["@alice"])
        for summary, (expect_cc, expected_label) in cases.items():
            with self.subTest(summary=summary), patch.object(
                triage, "get_pr_files", return_value=[{"filename": "src/x.py"}]
            ), patch.object(triage, "get_pr_diff", return_value=""), patch.object(
                triage, "create_runner",
                return_value=SimpleNamespace(invoke=lambda *a, **k: _runner_result(summary)),
            ), patch.object(triage, "build_headless_env", return_value={}), patch.object(
                triage, "post_pr_comment"
            ) as comment, patch.object(triage, "set_pr_triage_label") as label:
                result = triage.run_pr_triage(self.cfg, self.store, _pr(11, "k" * 40))
            body = comment.call_args.args[2]
            self.assertEqual("@" in body.split("<!-- claimd-triage")[0], expect_cc)
            self.assertEqual(label.call_args.args[2], result["verdict"])
            self.assertEqual(result["label"], expected_label)

    # 8. 标签互斥：旧的 triage 状态被移除，triage:skip 保留
    def test_triage_label_replacement(self) -> None:
        captured: list[list[str]] = []
        with patch.object(gh_client, "run_gh", side_effect=lambda args, **kw: captured.append(args)):
            gh_client.set_pr_triage_label(
                self.root, 12, "MERGE_READY", ["triage:needs-fixes", "triage:skip"]
            )
        args = captured[0]
        self.assertIn("--remove-label", args)
        self.assertIn("triage:needs-fixes", args)
        self.assertIn("--add-label", args)
        self.assertIn("triage:merge-ready", args)
        self.assertNotIn("triage:skip", args)


class PrTriageBudgetTests(unittest.TestCase):
    def test_cost_exceeded_flags_and_downgrades(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp), env={})
            cfg.ensure_dirs()
            object.__setattr__(cfg, "triage_max_cost_per_pr_usd", 0.01)
            store = TaskStore(cfg.db_path)
            try:
                summary = "VERDICT: LOW_VALUE\n"
                with patch.object(
                    triage, "get_pr_files", return_value=[{"filename": "src/x.py"}]
                ), patch.object(triage, "get_pr_diff", return_value=""), patch.object(
                    triage, "create_runner",
                    return_value=SimpleNamespace(invoke=lambda *a, **k: _runner_result(summary, cost=0.5)),
                ), patch.object(triage, "build_headless_env", return_value={}), patch.object(
                    triage, "post_pr_comment"
                ), patch.object(triage, "set_pr_triage_label"):
                    result = triage.run_pr_triage(cfg, store, _pr(13, "l" * 40))
                self.assertIn("cost_exceeded", result["hard_flags"])
                self.assertEqual(result["verdict"], "NEEDS_DECISION")
                self.assertGreaterEqual(store.sum_daily_cost(int(time.time()) - 60), 0.5)
                row = store.get_pr_triage(13)
                assert row is not None
                self.assertEqual(row["last_triaged_sha"], "l" * 40)
            finally:
                store.close()


class TriagePromptPassThroughTests(unittest.TestCase):
    """审查员反馈：大 diff 不得被内层静默截断；PR body 必须从列表接口透传。"""

    def test_large_diff_reaches_prompt_without_inner_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp), env={})
            diff = "a" * 25000 + "TAIL_MARKER_9c1f\n"
            prompt = triage.build_triage_prompt(
                cfg, _pr(3, "a" * 40, body="Closes #1"), [], diff, []
            )
            self.assertIn("TAIL_MARKER_9c1f", prompt)
            self.assertGreaterEqual(len(prompt), len(diff))

    def test_pr_body_and_cross_repo_survive_summary(self) -> None:
        rest = gh_client._pr_summary_from_rest(
            {
                "number": 9,
                "title": "t",
                "body": "body from rest",
                "head": {
                    "ref": "agent/issue-1",
                    "sha": "s",
                    "repo": {"full_name": "fork/r"},
                },
                "base": {"ref": "main", "repo": {"full_name": "sakura-del/r"}},
                "user": {"login": "alice"},
                "draft": False,
                "labels": [],
                "html_url": "u",
                "updated_at": "t",
                "created_at": "t",
            }
        )
        self.assertEqual(rest["body"], "body from rest")
        self.assertTrue(rest["is_cross_repo"])
        gh = gh_client._pr_summary_from_gh(
            {
                "number": 9,
                "title": "t",
                "body": "body from gh",
                "headRefName": "agent/issue-1",
                "headRefOid": "s",
                "baseRefName": "main",
                "author": {"login": "alice"},
                "labels": [],
                "url": "u",
                "updatedAt": "t",
                "createdAt": "t",
                "isCrossRepository": False,
            }
        )
        self.assertEqual(gh["body"], "body from gh")
        self.assertFalse(gh["is_cross_repo"])

    def test_cross_repo_branch_prefix_is_not_internal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp), env={})
            pr = _pr(11, "s" * 40, head_ref="agent/issue-1", is_cross_repo=True)
            self.assertFalse(triage.is_internal_pr(cfg, pr))


if __name__ == "__main__":
    unittest.main()
