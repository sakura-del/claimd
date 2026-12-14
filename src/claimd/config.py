from __future__ import annotations

import json
import os
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping


def _detect_repo_root() -> Path:
    explicit = os.environ.get("CLAIMD_REPO_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=Path.cwd(),
        text=True,
        capture_output=True,
        check=False,
    )
    return Path(result.stdout.strip()).resolve() if result.returncode == 0 else Path.cwd().resolve()


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _as_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value]
    text = str(value).strip()
    if not text:
        return []
    if text.startswith("["):
        return [str(item) for item in json.loads(text)]
    return [item.strip() for item in text.split(",") if item.strip()]


@dataclass
class Config:
    repo_root: Path = field(default_factory=_detect_repo_root)
    runtime_dir: Path | None = None
    worktree_root: Path | None = None
    logs_dir: Path | None = None
    db_path: Path | None = None

    base_branch: str = "main"
    branch_prefix: str = "agent/issue-"
    bot_github_login: str = ""
    review_bots: list[str] = field(default_factory=lambda: ["coderabbitai"])
    auto_claim_ci_issues: bool = False
    max_open_ci_issues: int = 3
    mark_pr_ready_on_green: bool = False
    trusted_users: list[str] = field(default_factory=list)
    auto_assign_bot: bool = False
    maintainers: list[str] = field(default_factory=list)
    pr_language: str = "auto"

    triage_enabled: bool = False
    triage_scope: str = "all"
    triage_provider: str = ""
    triage_model: str = ""
    triage_max_turns: int = 12
    triage_max_diff_chars: int = 40000
    triage_require_ci_green: bool = True
    triage_max_cost_per_pr_usd: float = 0.50
    triage_notify_on: list[str] = field(
        default_factory=lambda: ["merge-ready", "needs-decision"]
    )

    poll_interval_sec: int = 60
    max_concurrent_workers: int = 2
    lease_duration_sec: int = 5400
    grace_duration_sec: int = 1800
    pr_debounce_sec: int = 240
    log_retention_days: int = 14
    log_file: Path | None = None
    log_max_bytes: int = 10 * 1024 * 1024
    log_backup_count: int = 5
    ci_lookback_hours: int = 72
    max_cost_per_issue_usd: float = 0.0
    max_daily_cost_usd: float = 0.0

    claude_timeout_sec: int = 5100
    claude_max_turns: int = 80
    claude_model: str = ""
    claude_strict_mcp: bool = True
    claude_mcp_config: str = ""
    claude_invoke_retries: int = 2
    claude_retry_backoff_sec: int = 30

    max_changed_files: int = 8
    protected_paths: list[str] = field(default_factory=lambda: ["docs/", "contracts/"])
    ci_protected_paths: list[str] = field(default_factory=lambda: [".github/"])
    nix_hash_check: bool = False
    test_cmd: str = ""
    docs_cmd: str = ""
    custom_script: str = ""
    max_local_gate_retries: int = 2
    gate_timeout_sec: int = 300
    max_changed_lines: int = 800
    max_file_size_kb: int = 2048
    secret_scan: bool = True

    port_base: int = 21000
    db_url_template: str = ""
    worktree_init_cmd: str = ""

    max_pr_fix_rounds: int = 3
    max_failed_attempts: int = 3
    failure_window_hours: int = 6
    runner_provider: str = "claude"
    runner_model: str = ""
    runner_timeout_sec: int = 0
    runner_max_turns: int = 0
    runner_extra_args: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.repo_root = Path(self.repo_root).expanduser().resolve()
        lang = str(self.pr_language or "auto").strip().lower()
        self.pr_language = lang if lang in {"auto", "en", "zh"} else "auto"
        self.runner_provider = str(self.runner_provider or "claude").strip().lower()
        self.triage_provider = str(self.triage_provider or "").strip().lower()
        self.runner_model = str(self.runner_model or "").strip()
        self.runner_extra_args = [str(item) for item in self.runner_extra_args]
        scope = str(self.triage_scope or "all").strip().lower()
        self.triage_scope = scope if scope in {"all", "internal", "external"} else "all"
        self.triage_notify_on = [str(item).strip().lower() for item in self.triage_notify_on]
        self.runtime_dir = Path(self.runtime_dir or self.repo_root / ".claimd").expanduser().resolve()
        self.worktree_root = Path(
            self.worktree_root or self.repo_root.parent / "claimd-worktrees"
        ).expanduser().resolve()
        self.logs_dir = Path(self.logs_dir or self.runtime_dir / "logs").expanduser().resolve()
        self.db_path = Path(self.db_path or self.runtime_dir / "state.db").expanduser().resolve()
        raw_log_file = str(self.log_file).strip() if self.log_file is not None else ""
        if raw_log_file:
            resolved_log = Path(raw_log_file).expanduser()
            if not resolved_log.is_absolute():
                resolved_log = self.repo_root / resolved_log
            self.log_file = resolved_log.resolve()
        else:
            self.log_file = None
        self.log_max_bytes = max(0, int(self.log_max_bytes))
        self.log_backup_count = max(0, int(self.log_backup_count))

    @property
    def base_ref(self) -> str:
        return f"origin/{self.base_branch}"

    @property
    def bot_login(self) -> str:
        """Preferred alias; ``bot_github_login`` remains the internal field name."""
        return self.bot_github_login

    @property
    def effective_runner_model(self) -> str:
        """``[runner].model`` with legacy fallback to ``[claude].model``."""
        return self.runner_model or self.claude_model

    @property
    def effective_runner_timeout_sec(self) -> int:
        """``[runner].timeout_sec`` with legacy fallback to ``[claude].timeout_sec``."""
        return self.runner_timeout_sec or self.claude_timeout_sec

    @property
    def effective_runner_max_turns(self) -> int:
        """``[runner].max_turns`` with legacy fallback to ``[claude].max_turns``."""
        return self.runner_max_turns or self.claude_max_turns

    @property
    def effective_triage_provider(self) -> str:
        """Triage backend; empty means "same as the worker backend"."""
        return self.triage_provider or self.runner_provider

    def ensure_dirs(self) -> None:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.worktree_root.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)


_ENV_FIELDS: dict[str, tuple[str, str]] = {
    "CLAIMD_REPO_ROOT": ("repo_root", "path"),
    "CLAIMD_RUNTIME_DIR": ("runtime_dir", "path"),
    "CLAIMD_WORKTREE_ROOT": ("worktree_root", "path"),
    "CLAIMD_BASE_BRANCH": ("base_branch", "str"),
    "CLAIMD_BRANCH_PREFIX": ("branch_prefix", "str"),
    "CLAIMD_BOT_LOGIN": ("bot_github_login", "str"),
    "CLAIMD_REVIEW_BOTS": ("review_bots", "list"),
    "CLAIMD_AUTO_CLAIM_CI_ISSUES": ("auto_claim_ci_issues", "bool"),
    "CLAIMD_MAX_OPEN_CI_ISSUES": ("max_open_ci_issues", "int"),
    "CLAIMD_MARK_PR_READY_ON_GREEN": ("mark_pr_ready_on_green", "bool"),
    "CLAIMD_TRUSTED_USERS": ("trusted_users", "list"),
    "CLAIMD_AUTO_ASSIGN_BOT": ("auto_assign_bot", "bool"),
    "CLAIMD_MAINTAINERS": ("maintainers", "list"),
    "CLAIMD_PR_LANGUAGE": ("pr_language", "str"),
    "CLAIMD_TRIAGE_ENABLED": ("triage_enabled", "bool"),
    "CLAIMD_TRIAGE_SCOPE": ("triage_scope", "str"),
    "CLAIMD_TRIAGE_PROVIDER": ("triage_provider", "str"),
    "CLAIMD_TRIAGE_MODEL": ("triage_model", "str"),
    "CLAIMD_TRIAGE_MAX_TURNS": ("triage_max_turns", "int"),
    "CLAIMD_TRIAGE_MAX_DIFF_CHARS": ("triage_max_diff_chars", "int"),
    "CLAIMD_TRIAGE_REQUIRE_CI_GREEN": ("triage_require_ci_green", "bool"),
    "CLAIMD_TRIAGE_MAX_COST_PER_PR_USD": ("triage_max_cost_per_pr_usd", "float"),
    "CLAIMD_TRIAGE_NOTIFY_ON": ("triage_notify_on", "list"),
    "CLAIMD_CI_LOOKBACK_HOURS": ("ci_lookback_hours", "int"),
    "CLAIMD_MAX_COST_PER_ISSUE_USD": ("max_cost_per_issue_usd", "float"),
    "CLAIMD_MAX_DAILY_COST_USD": ("max_daily_cost_usd", "float"),
    "CLAIMD_POLL_INTERVAL": ("poll_interval_sec", "int"),
    "CLAIMD_MAX_WORKERS": ("max_concurrent_workers", "int"),
    "CLAIMD_LEASE_DURATION_SEC": ("lease_duration_sec", "int"),
    "CLAIMD_GRACE_DURATION_SEC": ("grace_duration_sec", "int"),
    "CLAIMD_PR_DEBOUNCE_SEC": ("pr_debounce_sec", "int"),
    "CLAIMD_LOG_RETENTION_DAYS": ("log_retention_days", "int"),
    "CLAIMD_LOG_FILE": ("log_file", "path"),
    "CLAIMD_LOG_MAX_BYTES": ("log_max_bytes", "int"),
    "CLAIMD_LOG_BACKUP_COUNT": ("log_backup_count", "int"),
    "CLAIMD_CLAUDE_TIMEOUT": ("claude_timeout_sec", "int"),
    "CLAIMD_CLAUDE_MAX_TURNS": ("claude_max_turns", "int"),
    "CLAIMD_CLAUDE_MODEL": ("claude_model", "str"),
    "CLAIMD_CLAUDE_STRICT_MCP": ("claude_strict_mcp", "bool"),
    "CLAIMD_CLAUDE_MCP_CONFIG": ("claude_mcp_config", "str"),
    "CLAIMD_CLAUDE_INVOKE_RETRIES": ("claude_invoke_retries", "int"),
    "CLAIMD_CLAUDE_RETRY_BACKOFF": ("claude_retry_backoff_sec", "int"),
    "CLAIMD_MAX_CHANGED_FILES": ("max_changed_files", "int"),
    "CLAIMD_PROTECTED_PATHS": ("protected_paths", "list"),
    "CLAIMD_CI_PROTECTED_PATHS": ("ci_protected_paths", "list"),
    "CLAIMD_NIX_HASH_CHECK": ("nix_hash_check", "bool"),
    "CLAIMD_TEST_CMD": ("test_cmd", "str"),
    "CLAIMD_DOCS_CMD": ("docs_cmd", "str"),
    "CLAIMD_CUSTOM_SCRIPT": ("custom_script", "str"),
    "CLAIMD_MAX_LOCAL_RETRIES": ("max_local_gate_retries", "int"),
    "CLAIMD_GATE_TIMEOUT_SEC": ("gate_timeout_sec", "int"),
    "CLAIMD_MAX_CHANGED_LINES": ("max_changed_lines", "int"),
    "CLAIMD_MAX_FILE_SIZE_KB": ("max_file_size_kb", "int"),
    "CLAIMD_SECRET_SCAN": ("secret_scan", "bool"),
    "CLAIMD_PORT_BASE": ("port_base", "int"),
    "CLAIMD_WORKTREE_INIT_CMD": ("worktree_init_cmd", "str"),
    "CLAIMD_DB_URL_TEMPLATE": ("db_url_template", "str"),
    "CLAIMD_MAX_PR_FIX_ROUNDS": ("max_pr_fix_rounds", "int"),
    "CLAIMD_MAX_FAILED_ATTEMPTS": ("max_failed_attempts", "int"),
    "CLAIMD_FAILURE_WINDOW_HOURS": ("failure_window_hours", "int"),
    "CLAIMD_RUNNER_PROVIDER": ("runner_provider", "str"),
    "CLAIMD_RUNNER_MODEL": ("runner_model", "str"),
    "CLAIMD_RUNNER_TIMEOUT": ("runner_timeout_sec", "int"),
    "CLAIMD_RUNNER_MAX_TURNS": ("runner_max_turns", "int"),
    "CLAIMD_RUNNER_EXTRA_ARGS": ("runner_extra_args", "list"),
}


def load_config(repo_root: str | Path | None = None, env: Mapping[str, str] | None = None) -> Config:
    """Load repository TOML first, then apply explicit CLAIMD_* environment overrides."""
    root = Path(repo_root).expanduser().resolve() if repo_root is not None else _detect_repo_root()
    config_path = root / ".claimd.toml"
    data: dict[str, Any] = {}
    if config_path.exists():
        try:
            with config_path.open("rb") as handle:
                data = tomllib.load(handle)
        except (tomllib.TOMLDecodeError, OSError) as exc:
            raise ValueError(f"Invalid {config_path}: {exc}") from exc

    values: dict[str, Any] = {"repo_root": root}
    section_fields = {
        "repo": {
            "base_branch": "base_branch", "branch_prefix": "branch_prefix",
            "bot_login": "bot_github_login", "review_bots": "review_bots",
            "auto_claim_ci_issues": "auto_claim_ci_issues",
            "max_open_ci_issues": "max_open_ci_issues",
            "mark_pr_ready_on_green": "mark_pr_ready_on_green",
            "trusted_users": "trusted_users",
            "auto_assign_bot": "auto_assign_bot",
            "maintainers": "maintainers",
            "pr_language": "pr_language",
        },
        "daemon": {
            "poll_interval_sec": "poll_interval_sec", "max_workers": "max_concurrent_workers",
            "lease_duration_sec": "lease_duration_sec", "grace_duration_sec": "grace_duration_sec",
            "pr_debounce_sec": "pr_debounce_sec", "log_retention_days": "log_retention_days",
            "log_file": "log_file",
            "log_max_bytes": "log_max_bytes",
            "log_backup_count": "log_backup_count",
            "ci_lookback_hours": "ci_lookback_hours",
            "max_cost_per_issue_usd": "max_cost_per_issue_usd",
            "max_daily_cost_usd": "max_daily_cost_usd",
            "max_pr_fix_rounds": "max_pr_fix_rounds",
            "max_failed_attempts": "max_failed_attempts",
            "failure_window_hours": "failure_window_hours",
        },
        "claude": {
            "timeout_sec": "claude_timeout_sec", "max_turns": "claude_max_turns",
            "model": "claude_model", "strict_mcp": "claude_strict_mcp",
            "mcp_config": "claude_mcp_config",
            "invoke_retries": "claude_invoke_retries",
            "retry_backoff_sec": "claude_retry_backoff_sec",
        },
        "triage": {
            "enabled": "triage_enabled", "scope": "triage_scope",
            "provider": "triage_provider", "model": "triage_model",
            "max_turns": "triage_max_turns", "max_diff_chars": "triage_max_diff_chars",
            "require_ci_green": "triage_require_ci_green",
            "max_cost_per_pr_usd": "triage_max_cost_per_pr_usd",
            "notify_on": "triage_notify_on",
        },
        "gates": {
            "max_changed_files": "max_changed_files", "protected_paths": "protected_paths",
            "ci_protected_paths": "ci_protected_paths",
            "nix_hash_check": "nix_hash_check", "test_cmd": "test_cmd", "docs_cmd": "docs_cmd",
            "custom_script": "custom_script", "max_local_retries": "max_local_gate_retries",
            "gate_timeout_sec": "gate_timeout_sec", "max_changed_lines": "max_changed_lines",
            "max_file_size_kb": "max_file_size_kb", "secret_scan": "secret_scan",
        },
        "isolation": {"port_base": "port_base", "worktree_init_cmd": "worktree_init_cmd"},
        "paths": {"runtime_dir": "runtime_dir", "worktree_root": "worktree_root"},
        "runner": {
            "provider": "runner_provider", "model": "runner_model",
            "timeout_sec": "runner_timeout_sec", "max_turns": "runner_max_turns",
            "extra_args": "runner_extra_args",
        },
    }
    for section, fields in section_fields.items():
        section_data = data.get(section, {})
        if not isinstance(section_data, dict):
            raise ValueError(f"{config_path}: [{section}] must be a table")
        for key, field_name in fields.items():
            if key in section_data:
                values[field_name] = section_data[key]

    # [paths] 中的相对路径按仓库根解析，避免依赖进程 CWD。
    for path_key in ("runtime_dir", "worktree_root"):
        raw_path = values.get(path_key)
        if raw_path:
            resolved = Path(str(raw_path)).expanduser()
            if not resolved.is_absolute():
                resolved = root / resolved
            values[path_key] = resolved

    overrides = os.environ if env is None else env
    explicit_root = repo_root is not None
    env_has_explicit_root = env is not None and "CLAIMD_REPO_ROOT" in env
    for env_name, (field_name, kind) in _ENV_FIELDS.items():
        if env_name not in overrides:
            continue
        if env_name == "CLAIMD_REPO_ROOT" and explicit_root and not env_has_explicit_root:
            # 显式 repo_root 参数优先，避免全局环境变量把调用方目标仓库改掉。
            continue
        raw = overrides[env_name]
        if kind in ("int", "bool", "path", "float") and str(raw).strip() == "":
            # Docker .env 常见空占位：跳过而非 int("") 崩溃。
            continue
        if kind == "bool":
            values[field_name] = _as_bool(raw)
        elif kind == "int":
            values[field_name] = int(raw)
        elif kind == "float":
            values[field_name] = float(raw)
        elif kind == "list":
            values[field_name] = _as_list(raw)
        else:
            values[field_name] = raw
    return Config(**values)
