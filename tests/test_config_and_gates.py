from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from claimd.config import load_config
from claimd.gates import run_quality_and_escalation_gates


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class ConfigAndGateTests(unittest.TestCase):
    def test_toml_and_environment_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".claimd.toml").write_text(
                '[repo]\nbase_branch="develop"\nbranch_prefix="bot/"\n'
                '[daemon]\nmax_workers=3\n[gates]\nprotected_paths=["docs/","*.nix"]\n',
                encoding="utf-8",
            )
            cfg = load_config(repo, env={"CLAIMD_BASE_BRANCH": "main", "CLAIMD_MAX_WORKERS": "4"})
            self.assertEqual(cfg.base_branch, "main")
            self.assertEqual(cfg.branch_prefix, "bot/")
            self.assertEqual(cfg.max_concurrent_workers, 4)
            self.assertEqual(cfg.protected_paths, ["docs/", "*.nix"])
            self.assertEqual(cfg.runtime_dir, (repo / ".claimd").resolve())
            self.assertEqual(cfg.test_cmd, "")

    def test_paths_language_and_default_max_turns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".claimd.toml").write_text(
                '[paths]\nruntime_dir="rt"\nworktree_root="wt"\n'
                '[repo]\npr_language="en"\n',
                encoding="utf-8",
            )
            cfg = load_config(repo, env={})
            self.assertEqual(cfg.runtime_dir, (repo / "rt").resolve())
            self.assertEqual(cfg.worktree_root, (repo / "wt").resolve())
            self.assertEqual(cfg.pr_language, "en")
            self.assertEqual(cfg.claude_max_turns, 80)
            cfg2 = load_config(
                repo,
                env={
                    "CLAIMD_RUNTIME_DIR": str(repo / "rt2"),
                    "CLAIMD_PR_LANGUAGE": "zh",
                },
            )
            self.assertEqual(cfg2.runtime_dir, (repo / "rt2").resolve())
            self.assertEqual(cfg2.pr_language, "zh")

    def test_cost_budget_defaults_and_env_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            cfg = load_config(repo, env={})
            self.assertEqual(cfg.max_cost_per_issue_usd, 0.0)
            self.assertEqual(cfg.max_daily_cost_usd, 0.0)
            cfg2 = load_config(
                repo,
                env={
                    "CLAIMD_MAX_COST_PER_ISSUE_USD": "2.5",
                    "CLAIMD_MAX_DAILY_COST_USD": "10",
                },
            )
            self.assertAlmostEqual(cfg2.max_cost_per_issue_usd, 2.5)
            self.assertAlmostEqual(cfg2.max_daily_cost_usd, 10.0)
            (repo / ".claimd.toml").write_text(
                "[daemon]\nmax_cost_per_issue_usd = 1.25\nmax_daily_cost_usd = 4.5\n",
                encoding="utf-8",
            )
            cfg3 = load_config(repo, env={})
            self.assertAlmostEqual(cfg3.max_cost_per_issue_usd, 1.25)
            self.assertAlmostEqual(cfg3.max_daily_cost_usd, 4.5)

    def _branch_with_files(
        self, root: Path, names: list[str], contents: dict[str, str] | None = None
    ) -> Path:
        wt = root / "wt"
        wt.mkdir()
        git(wt, "init", "-b", "main")
        git(wt, "config", "user.name", "Test User")
        git(wt, "config", "user.email", "test@example.invalid")
        # Windows 上 autocrlf 会把 .sh 的 LF 转成 CRLF，bash 会把 "0\r" 当成非法数字。
        git(wt, "config", "core.autocrlf", "false")
        (wt / "base.txt").write_text("base\n", encoding="utf-8")
        git(wt, "add", "base.txt")
        git(wt, "commit", "-m", "chore: base")
        git(wt, "remote", "add", "origin", str(wt))
        git(wt, "fetch", "origin", "+refs/heads/main:refs/remotes/origin/main")
        git(wt, "checkout", "-b", "agent/issue-1")
        for name in names:
            path = wt / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                (contents or {}).get(name, "changed\n"), encoding="utf-8", newline="\n"
            )
        git(wt, "add", ".")
        git(wt, "commit", "-m", "fix: change files")
        return wt

    def test_file_limit_returns_42_and_allow_flag_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = self._branch_with_files(Path(tmp), ["a.txt", "b.txt"])
            cfg = load_config(wt, env={})
            object.__setattr__(cfg, "max_changed_files", 1)
            code, message = run_quality_and_escalation_gates(cfg, wt, [], os.environ.copy())
            self.assertEqual(code, 42)
            self.assertIn("ESCALATION", message)
            code, _ = run_quality_and_escalation_gates(cfg, wt, ["allow:large-diff"], os.environ.copy())
            self.assertEqual(code, 0)

    def test_protected_glob_returns_42(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = self._branch_with_files(Path(tmp), ["docs/guide.md"])
            cfg = load_config(wt, env={})
            code, message = run_quality_and_escalation_gates(cfg, wt, [], os.environ.copy())
            self.assertEqual(code, 42)
            self.assertIn("allow:docs", message)

    def test_empty_branch_returns_10(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = self._branch_with_files(Path(tmp), ["a.txt"])
            git(wt, "reset", "--hard", "origin/main")
            cfg = load_config(wt, env={})
            code, message = run_quality_and_escalation_gates(cfg, wt, [], os.environ.copy())
            self.assertEqual(code, 10)
            self.assertIn("ERR_NO_CHANGES", message)

    def test_v020_fields_toml_and_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".claimd.toml").write_text(
                "[repo]\ntrusted_users=[\"alice\"]\nauto_assign_bot=true\nmaintainers=[\"@bob\"]\n"
                "auto_claim_ci_issues=false\nmax_open_ci_issues=0\n"
                "[daemon]\nmax_workers=5\nci_lookback_hours=6\n"
                "[gates]\nci_protected_paths=[\".github/\", \".ci/\"]\n",
                encoding="utf-8",
            )
            cfg = load_config(repo, env={})
            self.assertEqual(cfg.trusted_users, ["alice"])
            self.assertTrue(cfg.auto_assign_bot)
            self.assertEqual(cfg.maintainers, ["@bob"])
            self.assertEqual(cfg.max_concurrent_workers, 5)
            # 已移除的 main CI 自动建单开关仍可能留在旧仓配置里，必须被忽略而不是报错或复活。
            self.assertFalse(hasattr(cfg, "auto_claim_ci_issues"))
            self.assertFalse(hasattr(cfg, "max_open_ci_issues"))
            self.assertFalse(hasattr(cfg, "ci_lookback_hours"))
            self.assertEqual(cfg.ci_protected_paths, [".github/", ".ci/"])
            cfg_env = load_config(
                repo,
                env={
                    "CLAIMD_TRUSTED_USERS": "carol,dave",
                    "CLAIMD_AUTO_ASSIGN_BOT": "false",
                    "CLAIMD_MAINTAINERS": "eve",
                    "CLAIMD_CI_PROTECTED_PATHS": ".github/",
                },
            )
            self.assertEqual(cfg_env.trusted_users, ["carol", "dave"])
            self.assertFalse(cfg_env.auto_assign_bot)
            self.assertEqual(cfg_env.maintainers, ["eve"])
            self.assertEqual(cfg_env.ci_protected_paths, [".github/"])

    def test_empty_numeric_env_placeholders_are_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(
                Path(tmp),
                env={
                    "CLAIMD_MAX_WORKERS": "",
                    "CLAIMD_CLAUDE_INVOKE_RETRIES": "  ",
                    "CLAIMD_DAEMON_POLL_INTERVAL": "",
                },
            )
            self.assertEqual(cfg.max_concurrent_workers, 2)
            self.assertEqual(cfg.claude_invoke_retries, 2)

    def test_explicit_repo_root_beats_global_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            target.mkdir()
            other = Path(tmp) / "other"
            other.mkdir()
            with unittest.mock.patch.dict(os.environ, {"CLAIMD_REPO_ROOT": str(other)}, clear=False):
                cfg = load_config(target)
                self.assertEqual(cfg.repo_root, target.resolve())
                cfg_env = load_config(target, env={"CLAIMD_REPO_ROOT": str(other)})
                self.assertEqual(cfg_env.repo_root, other.resolve())

    def test_github_workflow_needs_allow_ci(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = self._branch_with_files(Path(tmp), [".github/workflows/ci.yml"])
            cfg = load_config(wt, env={})
            code, message = run_quality_and_escalation_gates(cfg, wt, [], os.environ.copy())
            self.assertEqual(code, 42)
            self.assertIn("allow:ci", message)
            # allow:docs must NOT bypass the CI protection.
            code, message = run_quality_and_escalation_gates(
                cfg, wt, ["allow:docs"], os.environ.copy()
            )
            self.assertEqual(code, 42)
            self.assertIn("allow:ci", message)
            code, _ = run_quality_and_escalation_gates(
                cfg, wt, ["allow:ci"], os.environ.copy()
            )
            self.assertEqual(code, 0)

    def test_non_ascii_protected_path_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = self._branch_with_files(Path(tmp), ["docs/指南.md"])
            cfg = load_config(wt, env={})
            code, message = run_quality_and_escalation_gates(cfg, wt, [], os.environ.copy())
            self.assertEqual(code, 42)
            self.assertIn("allow:docs", message)

    def test_gate_hardening_config_defaults_and_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".claimd.toml").write_text(
                "[gates]\ngate_timeout_sec=45\nmax_changed_lines=120\n"
                "max_file_size_kb=512\nsecret_scan=false\n",
                encoding="utf-8",
            )
            cfg = load_config(repo, env={})
            self.assertEqual(cfg.gate_timeout_sec, 45)
            self.assertEqual(cfg.max_changed_lines, 120)
            self.assertEqual(cfg.max_file_size_kb, 512)
            self.assertFalse(cfg.secret_scan)
            cfg_env = load_config(
                repo,
                env={
                    "CLAIMD_GATE_TIMEOUT_SEC": "9",
                    "CLAIMD_MAX_CHANGED_LINES": "11",
                    "CLAIMD_MAX_FILE_SIZE_KB": "33",
                    "CLAIMD_SECRET_SCAN": "true",
                },
            )
            self.assertEqual(cfg_env.gate_timeout_sec, 9)
            self.assertEqual(cfg_env.max_changed_lines, 11)
            self.assertEqual(cfg_env.max_file_size_kb, 33)
            self.assertTrue(cfg_env.secret_scan)
        with tempfile.TemporaryDirectory() as empty:
            defaults = load_config(Path(empty), env={})
            self.assertEqual(defaults.gate_timeout_sec, 300)
            self.assertEqual(defaults.max_changed_lines, 800)
            self.assertEqual(defaults.max_file_size_kb, 2048)
            self.assertTrue(defaults.secret_scan)

    def test_gate_timeout_returns_124(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = self._branch_with_files(Path(tmp), ["a.txt"])
            cfg = load_config(wt, env={})
            object.__setattr__(
                cfg, "custom_script", f'{sys.executable} -c "import time; time.sleep(5)"'
            )
            object.__setattr__(cfg, "gate_timeout_sec", 1)
            code, message = run_quality_and_escalation_gates(cfg, wt, [], os.environ.copy())
            self.assertEqual(code, 124)
            self.assertIn("GATE_TIMEOUT", message)

    def test_changed_line_limit_returns_42_with_allow_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = self._branch_with_files(Path(tmp), ["a.txt", "b.txt"])
            cfg = load_config(wt, env={})
            object.__setattr__(cfg, "max_changed_lines", 1)
            code, message = run_quality_and_escalation_gates(cfg, wt, [], os.environ.copy())
            self.assertEqual(code, 42)
            self.assertIn("line count", message)
            self.assertIn("allow:large-diff", message)
            code, _ = run_quality_and_escalation_gates(
                cfg, wt, ["allow:large-diff"], os.environ.copy()
            )
            self.assertEqual(code, 0)

    def test_large_file_returns_42_with_allow_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = self._branch_with_files(
                Path(tmp), ["assets/big.bin"], contents={"assets/big.bin": "x" * 3072}
            )
            cfg = load_config(wt, env={})
            object.__setattr__(cfg, "max_file_size_kb", 1)
            code, message = run_quality_and_escalation_gates(cfg, wt, [], os.environ.copy())
            self.assertEqual(code, 42)
            self.assertIn("file size", message)
            self.assertIn("assets/big.bin", message)
            code, _ = run_quality_and_escalation_gates(
                cfg, wt, ["allow:large-diff"], os.environ.copy()
            )
            self.assertEqual(code, 0)

    def test_secret_scan_returns_42_without_echoing_value(self) -> None:
        token = "ghp_" + "A" * 36
        with tempfile.TemporaryDirectory() as tmp:
            wt = self._branch_with_files(
                Path(tmp), ["leak.py"], contents={"leak.py": f"TOKEN = '{token}'\n"}
            )
            cfg = load_config(wt, env={})
            code, message = run_quality_and_escalation_gates(cfg, wt, [], os.environ.copy())
            self.assertEqual(code, 42)
            self.assertIn("allow:secrets", message)
            self.assertIn("leak.py", message)
            self.assertIn("github_token", message)
            self.assertNotIn(token, message)
            code, _ = run_quality_and_escalation_gates(
                cfg, wt, ["allow:secrets"], os.environ.copy()
            )
            self.assertEqual(code, 0)
            object.__setattr__(cfg, "secret_scan", False)
            code, _ = run_quality_and_escalation_gates(cfg, wt, [], os.environ.copy())
            self.assertEqual(code, 0)

    def test_custom_script_is_protected_like_ci_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = self._branch_with_files(
                Path(tmp),
                ["scripts/gate.py"],
                contents={"scripts/gate.py": "import sys\nsys.exit(0)\n"},
            )
            cfg = load_config(wt, env={})
            object.__setattr__(cfg, "custom_script", f"{sys.executable} scripts/gate.py")
            code, message = run_quality_and_escalation_gates(cfg, wt, [], os.environ.copy())
            self.assertEqual(code, 42)
            self.assertIn("allow:ci", message)
            code, _ = run_quality_and_escalation_gates(cfg, wt, ["allow:ci"], os.environ.copy())
            self.assertEqual(code, 0)
            # 绝对路径写法也要识别为仓库内脚本。
            object.__setattr__(
                cfg, "custom_script", f"{sys.executable} {wt / 'scripts/gate.py'}"
            )
            code, message = run_quality_and_escalation_gates(cfg, wt, [], os.environ.copy())
            self.assertEqual(code, 42)
            self.assertIn("allow:ci", message)

    def test_test_cmd_and_docs_cmd_scripts_are_protected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = self._branch_with_files(
                Path(tmp),
                ["scripts/test-gate.py", "scripts/docs-gate.py"],
                contents={
                    "scripts/test-gate.py": "import sys\nsys.exit(0)\n",
                    "scripts/docs-gate.py": "import sys\nsys.exit(0)\n",
                },
            )
            cfg = load_config(wt, env={})
            object.__setattr__(cfg, "test_cmd", f"{sys.executable} scripts/test-gate.py")
            object.__setattr__(cfg, "docs_cmd", f"{sys.executable} scripts/docs-gate.py")
            code, message = run_quality_and_escalation_gates(cfg, wt, [], os.environ.copy())
            self.assertEqual(code, 42)
            self.assertIn("allow:ci", message)
            self.assertIn("scripts/test-gate.py", message)
            self.assertIn("scripts/docs-gate.py", message)
            code, _ = run_quality_and_escalation_gates(cfg, wt, ["allow:ci"], os.environ.copy())
            self.assertEqual(code, 0)

    def test_repo_root_claimd_toml_needs_allow_ci(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = self._branch_with_files(
                Path(tmp),
                [".claimd.toml"],
                contents={".claimd.toml": "[daemon]\npoll_interval_sec = 30\n"},
            )
            cfg = load_config(wt, env={})
            code, message = run_quality_and_escalation_gates(cfg, wt, [], os.environ.copy())
            self.assertEqual(code, 42)
            self.assertIn(".claimd.toml", message)
            self.assertIn("allow:ci", message)
            # allow:docs / allow:large-diff must NOT bypass .claimd.toml protection.
            code, message = run_quality_and_escalation_gates(
                cfg, wt, ["allow:docs", "allow:large-diff"], os.environ.copy()
            )
            self.assertEqual(code, 42)
            self.assertIn(".claimd.toml", message)
            self.assertIn("allow:ci", message)
            # With allow:ci this check passes while other gates still apply.
            code, _ = run_quality_and_escalation_gates(
                cfg, wt, ["allow:ci"], os.environ.copy()
            )
            self.assertEqual(code, 0)
            object.__setattr__(cfg, "test_cmd", f'{sys.executable} -c "import sys; sys.exit(1)"')
            code, _ = run_quality_and_escalation_gates(
                cfg, wt, ["allow:ci"], os.environ.copy()
            )
            self.assertEqual(code, 1)

    def test_claimd_toml_protected_even_with_custom_protected_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = self._branch_with_files(
                Path(tmp),
                [".claimd.toml"],
                contents={".claimd.toml": "[gates]\nci_protected_paths = []\nprotected_paths = []\n"},
            )
            cfg = load_config(wt, env={})
            object.__setattr__(cfg, "ci_protected_paths", [".ci/"])
            object.__setattr__(cfg, "protected_paths", ["specs/"])
            code, message = run_quality_and_escalation_gates(cfg, wt, [], os.environ.copy())
            self.assertEqual(code, 42)
            self.assertIn(".claimd.toml", message)
            self.assertIn("allow:ci", message)
            code, _ = run_quality_and_escalation_gates(
                cfg, wt, ["allow:ci"], os.environ.copy()
            )
            self.assertEqual(code, 0)

    def test_nested_claimd_toml_is_not_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = self._branch_with_files(
                Path(tmp),
                ["examples/.claimd.toml"],
                contents={"examples/.claimd.toml": "[daemon]\npoll_interval_sec = 30\n"},
            )
            cfg = load_config(wt, env={})
            code, _ = run_quality_and_escalation_gates(cfg, wt, [], os.environ.copy())
            self.assertEqual(code, 0)

    def _renamed_branch(self, root: Path, old: str, new: str, content: str = "") -> Path:
        wt = root / "wt"
        wt.mkdir()
        git(wt, "init", "-b", "main")
        git(wt, "config", "user.name", "Test User")
        git(wt, "config", "user.email", "test@example.invalid")
        git(wt, "config", "core.autocrlf", "false")
        old_path = wt / old
        old_path.parent.mkdir(parents=True, exist_ok=True)
        old_path.write_text(content or "base\n", encoding="utf-8", newline="\n")
        git(wt, "add", ".")
        git(wt, "commit", "-m", "chore: base")
        git(wt, "remote", "add", "origin", str(wt))
        git(wt, "fetch", "origin", "+refs/heads/main:refs/remotes/origin/main")
        git(wt, "checkout", "-b", "agent/issue-1")
        new_path = wt / new
        new_path.parent.mkdir(parents=True, exist_ok=True)
        git(wt, "mv", old, new)
        git(wt, "commit", "-m", "chore: rename protected file out")
        return wt

    def test_renamed_claimd_toml_still_needs_allow_ci(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = self._renamed_branch(
                Path(tmp),
                ".claimd.toml",
                "saved-config.toml",
                "[daemon]\npoll_interval_sec = 30\n",
            )
            cfg = load_config(wt, env={})
            code, message = run_quality_and_escalation_gates(cfg, wt, [], os.environ.copy())
            self.assertEqual(code, 42)
            self.assertIn(".claimd.toml", message)
            self.assertIn("allow:ci", message)
            code, _ = run_quality_and_escalation_gates(cfg, wt, ["allow:ci"], os.environ.copy())
            self.assertEqual(code, 0)

    def test_renamed_ci_workflow_still_needs_allow_ci(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = self._renamed_branch(
                Path(tmp),
                ".github/workflows/ci.yml",
                "ci-disabled.txt",
                "name: ci\n",
            )
            cfg = load_config(wt, env={})
            code, message = run_quality_and_escalation_gates(cfg, wt, [], os.environ.copy())
            self.assertEqual(code, 42)
            self.assertIn(".github/workflows/ci.yml", message)
            self.assertIn("allow:ci", message)


if __name__ == "__main__":
    unittest.main()
