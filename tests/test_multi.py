from __future__ import annotations

import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from claimd import cli
from claimd.config import load_config
from claimd.daemon import scan_claimable_issues
from claimd.db import TaskStore
from claimd.multi import (
    MultiRepoError,
    WorkerBudget,
    load_multi_config,
)


def _write_manifest(path: Path, repos: list[Path], **extra: object) -> None:
    lines = []
    limit = extra.get("max_total_workers")
    if limit is not None:
        lines.append(f"max_total_workers = {limit}")
    for repo in repos:
        lines.append("")
        lines.append("[[repos]]")
        lines.append(f'path = "{repo.as_posix()}"')
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _make_repo(tmp: Path, name: str) -> Path:
    repo = tmp / name
    repo.mkdir()
    return repo


class ManifestTests(unittest.TestCase):
    def test_loads_repos_and_global_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a = _make_repo(root, "repo-a")
            b = _make_repo(root, "repo-b")
            manifest = root / "repos.toml"
            _write_manifest(manifest, [a, b], max_total_workers=3)

            multi = load_multi_config(manifest, env={})

            self.assertEqual(multi.repo_roots, (a.resolve(), b.resolve()))
            self.assertEqual(multi.max_total_workers, 3)
            self.assertEqual(multi.manifest_path, manifest.resolve())

    def test_env_overrides_global_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / "repos.toml"
            _write_manifest(manifest, [_make_repo(root, "repo")], max_total_workers=2)
            multi = load_multi_config(manifest, env={"CLAIMD_MAX_TOTAL_WORKERS": "5"})
            self.assertEqual(multi.max_total_workers, 5)

    def test_missing_manifest_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(MultiRepoError):
                load_multi_config(Path(tmp) / "nope.toml", env={})

    def test_empty_manifest_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "repos.toml"
            manifest.write_text("# no repos\n", encoding="utf-8")
            with self.assertRaises(MultiRepoError):
                load_multi_config(manifest, env={})

    def test_missing_repository_path_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / "repos.toml"
            _write_manifest(manifest, [root / "missing"])
            with self.assertRaises(MultiRepoError):
                load_multi_config(manifest, env={})

    def test_invalid_limit_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / "repos.toml"
            _write_manifest(manifest, [_make_repo(root, "repo")], max_total_workers=0)
            with self.assertRaises(MultiRepoError):
                load_multi_config(manifest, env={})


class WorkerBudgetTests(unittest.TestCase):
    def test_consume_never_goes_negative(self) -> None:
        budget = WorkerBudget(1)
        self.assertTrue(budget.consume())
        self.assertEqual(budget.remaining, 0)
        self.assertFalse(budget.consume())
        self.assertEqual(budget.remaining, 0)


class GlobalClaimBudgetTests(unittest.TestCase):
    def _candidates(self) -> list[dict]:
        return [{"number": n, "title": f"task {n}", "labels": [], "assignees": []} for n in (1, 2, 3)]

    def test_global_budget_caps_claims_across_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = load_config(root, env={})
            cfg.max_concurrent_workers = 2
            cfg.ensure_dirs()
            store = TaskStore(cfg.db_path)
            try:
                budget = WorkerBudget(1)
                with patch("claimd.daemon.list_claim_ready_issues", return_value=self._candidates()), patch(
                    "claimd.daemon.prepare_fresh_worktree", return_value=0
                ), patch("claimd.daemon.spawn_worker") as spawn, patch(
                    "claimd.daemon.set_issue_status_label"
                ), patch("claimd.daemon.post_fsm_comment"):
                    scan_claimable_issues(cfg, store, budget=budget)
                self.assertEqual(spawn.call_count, 1)
                self.assertEqual(budget.remaining, 0)
            finally:
                store.close()

    def test_without_budget_claims_up_to_per_repo_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = load_config(root, env={})
            cfg.max_concurrent_workers = 2
            cfg.ensure_dirs()
            store = TaskStore(cfg.db_path)
            try:
                with patch("claimd.daemon.list_claim_ready_issues", return_value=self._candidates()), patch(
                    "claimd.daemon.prepare_fresh_worktree", return_value=0
                ), patch("claimd.daemon.spawn_worker") as spawn, patch(
                    "claimd.daemon.set_issue_status_label"
                ), patch("claimd.daemon.post_fsm_comment"):
                    scan_claimable_issues(cfg, store)
                self.assertEqual(spawn.call_count, 2)
            finally:
                store.close()


class MultiDaemonTests(unittest.TestCase):
    def test_tick_calls_every_repo_and_isolates_failures(self) -> None:
        from claimd.multi import MultiRepoDaemon

        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("CLAIMD_")}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, clean_env, clear=True):
            root = Path(tmp)
            a = _make_repo(root, "repo-a")
            b = _make_repo(root, "repo-b")
            manifest = root / "repos.toml"
            _write_manifest(manifest, [a, b], max_total_workers=4)

            supervisor = MultiRepoDaemon(load_multi_config(manifest, env={}))
            calls = []

            def fake_run_tick(cfg, store, dry_run=False, budget=None):
                calls.append((cfg.repo_root, budget.remaining if budget else None))
                if cfg.repo_root == a.resolve():
                    raise RuntimeError("boom")
                if budget is not None:
                    budget.consume()

            try:
                with patch("claimd.daemon.run_tick", side_effect=fake_run_tick):
                    failures = supervisor.tick()
            finally:
                supervisor.close()

            self.assertEqual(failures, 1)
            self.assertEqual([c[0] for c in calls], [a.resolve(), b.resolve()])
            self.assertEqual(calls[0][1], 4)


class StatusAllTests(unittest.TestCase):
    def setUp(self) -> None:
        # Isolate from CLAIMD_* variables exported by an outer claimd runner.
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("CLAIMD_")}
        self._env_patch = patch.dict(os.environ, clean_env, clear=True)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    def test_status_all_json_aggregates_repos(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repos = [_make_repo(root, "repo-a"), _make_repo(root, "repo-b")]
            for repo in repos:
                cfg = load_config(repo, env={})
                cfg.ensure_dirs()
                store = TaskStore(cfg.db_path)
                try:
                    store.try_claim_issue(7, repo / "wts", [], 600)
                finally:
                    store.close()
            manifest = root / "repos.toml"
            _write_manifest(manifest, repos, max_total_workers=3)

            out = StringIO()
            with redirect_stdout(out):
                code = cli.main(["--repo", str(repos[0]), "status", "--all", "--json", "--manifest", str(manifest)])
            payload = json.loads(out.getvalue())

            self.assertEqual(code, 0)
            self.assertEqual(payload["max_total_workers"], 3)
            self.assertEqual(len(payload["repos"]), 2)
            self.assertEqual({entry["repo_root"] for entry in payload["repos"]}, {str(r.resolve()) for r in repos})
            self.assertEqual(payload["totals"]["tasks"], 2)

    def test_status_all_text_lists_each_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repos = [_make_repo(root, "repo-a"), _make_repo(root, "repo-b")]
            manifest = root / "repos.toml"
            _write_manifest(manifest, repos, max_total_workers=2)

            out = StringIO()
            with redirect_stdout(out):
                code = cli.main(["--repo", str(repos[0]), "status", "--all", "--manifest", str(manifest)])
            text = out.getvalue()

            self.assertEqual(code, 0)
            self.assertIn("MAX_TOTAL_WORKERS: 2", text)
            self.assertIn(f"== {repos[0].resolve()} ==", text)
            self.assertIn(f"== {repos[1].resolve()} ==", text)
            self.assertIn("TOTALS:", text)

    def test_status_without_all_keeps_single_repo_shape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = StringIO()
            with redirect_stdout(out):
                code = cli.main(["--repo", str(root), "status", "--json"])
            payload = json.loads(out.getvalue())
            self.assertEqual(code, 0)
            self.assertEqual(set(payload), {"daemon", "tasks"})
