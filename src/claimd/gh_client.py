from __future__ import annotations
import hashlib
import json
import logging
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

STATUS_LABELS = {
    "status:triage",
    "status:claim-ready",
    "status:claimed",
    "status:warned",
    "status:pr-opened",
    "status:needs-decision",
    "status:blocked-ci",
    "status:failed",
    "status:released",
}

# 必须在任何 tick 之前确保存在：daemon 开单 / 认领 / 升级都会用到。
REQUIRED_LABELS = {
    "status:triage": "D4C5F9",
    "status:claim-ready": "0E8A16",
    "status:claimed": "1D76DB",
    "status:warned": "FBCA04",
    "status:pr-opened": "5319E7",
    "status:needs-decision": "D93F0B",
    "status:blocked-ci": "FBCA04",
    "status:failed": "B60205",
    "status:released": "BFD4F2",
    "mode:plan": "6E7781",
    "bug": "D73A4A",
    "ci-broken": "B60205",
    "needs_proposal": "EDEDED",
    "allow:large-diff": "C2E0C6",
    "allow:docs": "C2E0C6",
    "allow:ci": "C2E0C6",
    "allow:nix": "C2E0C6",
    "allow:secrets": "C2E0C6",
    "triage:merge-ready": "0E8A16",
    "triage:needs-fixes": "FBCA04",
    "triage:low-value": "6E7781",
    "triage:needs-decision": "D93F0B",
    "triage:skip": "EDEDED",
}

TRUSTED_AUTHOR_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})

# PR 预审状态标签互斥；triage:skip 由人工添加，重审时永远不动它。
TRIAGE_STATUS_LABELS = (
    "triage:merge-ready",
    "triage:needs-fixes",
    "triage:low-value",
    "triage:needs-decision",
)
TRIAGE_VERDICT_LABELS = {
    "MERGE_READY": "triage:merge-ready",
    "NEEDS_FIXES": "triage:needs-fixes",
    "LOW_VALUE": "triage:low-value",
    "NEEDS_DECISION": "triage:needs-decision",
}

log = logging.getLogger("claimd.gh_client")

# gh 的只读查询与收敛式写入可以安全重试；评论、建单、建 PR 不属于幂等操作。
# 未识别的命令默认不重试，避免未来新增写操作被意外重放。
GH_MAX_ATTEMPTS = 3
GH_RETRY_BASE_DELAY_SEC = 1.0
GH_LOG_FETCH_TIMEOUT_SEC = 60.0
_GH_TRANSIENT_MARKERS = (
    "tls handshake timeout",
    "unexpected eof",
    "connection reset",
    "i/o timeout",
    "client.timeout exceeded",
    "timeout awaiting",
    "context deadline exceeded",
    "use of closed network connection",
)
_GH_READONLY_COMMANDS = frozenset(
    {
        ("auth", "token"),
        ("repo", "view"),
        ("issue", "view"),
        ("issue", "list"),
        ("pr", "view"),
        ("pr", "list"),
        ("pr", "diff"),
        ("run", "view"),
        ("run", "list"),
    }
)
_GH_IDEMPOTENT_WRITE_COMMANDS = frozenset(
    {
        ("issue", "edit"),
        ("pr", "edit"),
        ("pr", "ready"),
    }
)


def _gh_command_label(args: list[str]) -> str:
    """Short, non-sensitive command label for diagnostics (never include payloads)."""
    if len(args) >= 2:
        return f"{args[0]} {args[1]}"
    return args[0] if args else "gh"


def _gh_args_retry_safe(args: list[str]) -> bool:
    if not args:
        return False
    first = args[0].lower()
    second = args[1].lower() if len(args) > 1 else ""
    if first == "api":
        if second == "graphql":
            query_text = " ".join(args[2:]).lower()
            return "query" in query_text and "mutation" not in query_text
        if second == "user":
            return True
        return (
            second.startswith("repos/")
            and "/pulls/" in second
            and "/files" in second
        )
    if (first, second) in _GH_READONLY_COMMANDS:
        return True
    if (first, second) in _GH_IDEMPOTENT_WRITE_COMMANDS:
        return True
    if (first, second) == ("label", "create"):
        return "--force" in args
    return False


def _is_transient_gh_failure(stderr: str) -> bool:
    text = (stderr or "").lower()
    if any(marker in text for marker in _GH_TRANSIENT_MARKERS):
        return True
    # Go 的 net/http 常直接输出 `...: EOF`（未必带 unexpected 前缀）。
    return bool(re.search(r"\beof\b", text))


def _sanitize_gh_error(stderr: str, limit: int = 400) -> str:
    text = " ".join((stderr or "").split())
    text = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9_.\-=]+", "Bearer <redacted>", text)
    text = re.sub(
        r"(?i)\b(token|authorization|password|secret)\s*[:=]\s*\S+",
        r"\1=<redacted>",
        text,
    )
    text = re.sub(
        r"\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)\b",
        "<redacted>",
        text,
    )
    return text[:limit]


def run_gh(
    args: list[str],
    cwd: Path,
    check: bool = True,
    *,
    retry: bool | None = None,
    timeout_sec: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run gh, retrying transient transport failures for safe commands only.

    Retries are opt-out/in through ``retry``; the default policy retries read-only
    queries and explicitly idempotent writes at most three attempts in total
    (one initial attempt plus two retries) with 1s/2s backoff.
    """
    retry_allowed = _gh_args_retry_safe(args) if retry is None else retry
    max_attempts = GH_MAX_ATTEMPTS if retry_allowed else 1
    label = _gh_command_label(args)
    command = ["gh", *args]

    for attempt in range(1, max_attempts + 1):
        try:
            res = subprocess.run(
                command,
                cwd=cwd,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                check=False,
                timeout=timeout_sec,
            )
        except subprocess.TimeoutExpired:
            if retry_allowed and attempt < max_attempts:
                delay = GH_RETRY_BASE_DELAY_SEC * (2 ** (attempt - 1))
                log.warning(
                    "gh %s timed out after %ss (attempt %d/%d), retrying in %.1fs",
                    label,
                    timeout_sec,
                    attempt,
                    max_attempts,
                    delay,
                )
                time.sleep(delay)
                continue
            timed_out = subprocess.CompletedProcess(
                args=command,
                returncode=124,
                stdout="",
                stderr=(
                    f"command timed out after {timeout_sec}s"
                    if timeout_sec is not None
                    else "command timed out"
                ),
            )
            if retry_allowed:
                log.error(
                    "gh %s timed out after %d attempt(s): %s",
                    label,
                    max_attempts,
                    timed_out.stderr,
                )
            if check:
                timed_out.check_returncode()
            return timed_out

        transient = res.returncode != 0 and _is_transient_gh_failure(res.stderr or "")
        if res.returncode != 0 and transient and retry_allowed and attempt < max_attempts:
            delay = GH_RETRY_BASE_DELAY_SEC * (2 ** (attempt - 1))
            log.warning(
                "gh %s transient failure (attempt %d/%d, exit %d): %s; retrying in %.1fs",
                label,
                attempt,
                max_attempts,
                res.returncode,
                _sanitize_gh_error(res.stderr or ""),
                delay,
            )
            time.sleep(delay)
            continue

        if res.returncode != 0 and retry_allowed:
            if transient:
                log.error(
                    "gh %s failed after %d attempts (exit %d): %s",
                    label,
                    max_attempts,
                    res.returncode,
                    _sanitize_gh_error(res.stderr or ""),
                )
            else:
                log.warning(
                    "gh %s failed with non-retryable exit %d: %s",
                    label,
                    res.returncode,
                    _sanitize_gh_error(res.stderr or ""),
                )
        if check:
            res.check_returncode()
        return res

    # Unreachable: the loop always returns or raises.
    raise AssertionError("unreachable")


# ---------------------------------------------------------------------------
# Read-only REST polling with stdlib ETag conditional requests.
#
# Every daemon tick polls the same issue/CI lists. Doing that through `gh`
# subprocesses burns REST quota (5,000 req/h) and forks a process each time.
# `If-None-Match` + 304 responses do not count against GitHub's rate limit, so
# read-only polls go through urllib.request with an in-memory ETag cache.
# Writes (comments, labels, PRs) stay on the `gh` CLI, and any REST failure
# falls back to the original `gh` path.
# ---------------------------------------------------------------------------

_HTTP_CACHE: dict[str, tuple[str, Any]] = {}
_HTTP_TOKEN: dict[str, str] = {}
_REPO_SLUGS: dict[str, tuple[str, str]] = {}


def reset_http_cache() -> None:
    """测试与长期进程用：清空 ETag / token / 仓库名缓存。"""
    _HTTP_CACHE.clear()
    _HTTP_TOKEN.clear()
    _REPO_SLUGS.clear()


def _gh_token(repo_root: Path) -> str:
    if "token" not in _HTTP_TOKEN:
        token = (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
        if not token:
            res = run_gh(["auth", "token"], cwd=repo_root, check=False)
            token = (res.stdout or "").strip() if res.returncode == 0 else ""
        _HTTP_TOKEN["token"] = token
    return _HTTP_TOKEN["token"]


def _repo_slug(repo_root: Path) -> tuple[str, str] | None:
    key = str(repo_root)
    if key not in _REPO_SLUGS:
        try:
            _REPO_SLUGS[key] = get_repo_owner_name(repo_root)
        except Exception:
            return None
    return _REPO_SLUGS[key]


def _rest_get(repo_root: Path, path: str) -> Any | None:
    """GET a GitHub REST path with If-None-Match; return None when REST is unusable."""
    token = _gh_token(repo_root)
    if not token:
        return None
    url = f"https://api.github.com{path}"
    etag, cached = _HTTP_CACHE.get(url, ("", None))
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "claimd",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if etag:
        headers["If-None-Match"] = etag
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            if getattr(response, "status", 200) == 304:
                return cached
            data = json.loads(response.read() or b"null")
            new_etag = (response.headers.get("ETag") or "").strip()
            if new_etag:
                _HTTP_CACHE[url] = (new_etag, data)
            return data
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            return cached
        if exc.code in (401, 403):
            # 长驻 daemon 可能在启动时缓存了旧 token；认证失败后清掉，
            # 下一次 tick 重新从 env / `gh auth token` 读取。
            _HTTP_TOKEN.pop("token", None)
        return None
    except Exception:
        return None


def _rest_list_issues(repo_root: Path, label: str, per_page: int = 20) -> list[dict[str, Any]] | None:
    if not _gh_token(repo_root):
        return None
    slug = _repo_slug(repo_root)
    if slug is None:
        return None
    data = _rest_get(
        repo_root,
        f"/repos/{slug[0]}/{slug[1]}/issues"
        f"?state=open&labels={urllib.parse.quote(label)}&per_page={per_page}",
    )
    if not isinstance(data, list):
        return None
    issues: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict) or "pull_request" in item:
            continue
        issues.append(
            {
                "number": item.get("number"),
                "title": item.get("title") or "",
                "body": item.get("body") or "",
                "labels": [{"name": lb.get("name", "")} for lb in item.get("labels") or []],
                "assignees": [{"login": a.get("login", "")} for a in item.get("assignees") or []],
                "createdAt": item.get("created_at"),
            }
        )
    return issues


def ensure_labels(repo_root: Path) -> None:
    for name, color in REQUIRED_LABELS.items():
        run_gh(["label", "create", name, "--color", color, "--force"], cwd=repo_root, check=False)


def parse_iso_ts(iso_str: str | None) -> int:
    if not iso_str:
        return 0
    dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    return int(dt.timestamp())


def extract_allow_flags(labels: list[str]) -> list[str]:
    return sorted(lb for lb in labels if lb.startswith("allow:"))


def has_human_assignee(issue_data: dict[str, Any], bot_login: str) -> list[str]:
    """返回除机器人账号以外的人工 Assignee 登录名列表。"""
    bot = bot_login.strip().lower()
    humans: list[str] = []
    for user in issue_data.get("assignees") or []:
        login = (user.get("login") or "").strip()
        if login and login.lower() != bot:
            humans.append(login)
    return humans


def is_trusted_actor(
    login: str | None,
    author_association: str | None,
    trusted_users: list[str] | None = None,
    review_bots: list[str] | None = None,
) -> bool:
    """公开仓防注入：仅受信任维护者/白名单用户/配置的 Review Bot 文本可进入 Prompt。"""
    if (author_association or "").upper() in TRUSTED_AUTHOR_ASSOCIATIONS:
        return True
    actor = (login or "").strip().lower()
    if not actor:
        return False
    trusted = {
        item.lstrip("@").strip().lower()
        for item in (trusted_users or [])
        if item and item.strip()
    }
    if actor in trusted:
        return True
    return any(actor.startswith(prefix.lower()) for prefix in (review_bots or []) if prefix.strip())


def get_authenticated_login(repo_root: Path) -> str:
    res = run_gh(["api", "user", "--jq", ".login"], cwd=repo_root, check=False)
    return (res.stdout or "").strip() if res.returncode == 0 else ""


def assign_issue(repo_root: Path, issue_number: int, login: str) -> None:
    cleaned = login.strip().lstrip("@")
    if not cleaned:
        return
    run_gh(["issue", "edit", str(issue_number), "--add-assignee", cleaned], cwd=repo_root, check=False)


def request_pr_reviewers(
    repo_root: Path, pr_number: int, reviewers: list[str], bot_login: str = ""
) -> None:
    bot = bot_login.strip().lstrip("@").lower()
    clean: list[str] = []
    for item in reviewers:
        login = (item or "").strip().lstrip("@")
        if not login or login.lower() == bot or login.lower() in {c.lower() for c in clean}:
            continue
        clean.append(login)
    if clean:
        run_gh(
            ["pr", "edit", str(pr_number), "--add-reviewer", ",".join(clean)],
            cwd=repo_root,
            check=False,
        )


def format_maintainer_cc(maintainers: list[str], bot_login: str = "") -> str:
    bot = bot_login.strip().lstrip("@").lower()
    clean: list[str] = []
    for item in maintainers:
        login = (item or "").strip().lstrip("@")
        if login and login.lower() != bot:
            clean.append(login)
    return "\n\ncc " + " ".join(f"@{login}" for login in clean) if clean else ""


def set_issue_status_label(repo_root: Path, issue_number: int, target_label: str | None, current_labels: list[str] | None = None) -> None:
    if current_labels is None:
        info = get_issue_detail(repo_root, issue_number)
        current_labels = [lb["name"] for lb in info.get("labels", [])]

    to_remove = [lb for lb in current_labels if lb in STATUS_LABELS and lb != target_label]
    cmd = ["issue", "edit", str(issue_number)]
    for lb in to_remove:
        cmd.extend(["--remove-label", lb])
    if target_label and target_label not in current_labels:
        cmd.extend(["--add-label", target_label])
    if len(cmd) > 3:
        run_gh(cmd, cwd=repo_root, check=False)


def post_fsm_comment(repo_root: Path, issue_number: int, human_text: str, meta: dict[str, Any]) -> None:
    meta_json = json.dumps(meta, ensure_ascii=False, separators=(",", ":"))
    body = f"{human_text}\n\n<!-- claimd-fsm: {meta_json} -->"
    run_gh(["issue", "comment", str(issue_number), "--body", body], cwd=repo_root, check=False)


def list_claim_ready_issues(repo_root: Path) -> list[dict[str, Any]]:
    items = _rest_list_issues(repo_root, "status:claim-ready", per_page=20)
    if items is None:
        res = run_gh(
            [
                "issue", "list",
                "--state", "open",
                "--label", "status:claim-ready",
                "--limit", "20",
                "--json", "number,title,body,labels,assignees,createdAt",
            ],
            cwd=repo_root,
        )
        items = json.loads(res.stdout or "[]")
    # 需求未定型的 Issue（needs_proposal）不参与自动认领；与 status:claim-ready 互斥
    items = [
        it for it in items
        if not any(lb.get("name") == "needs_proposal" for lb in it.get("labels", []))
    ]
    items.sort(key=lambda x: x["number"])
    return items


def _pr_summary_from_rest(item: dict[str, Any]) -> dict[str, Any]:
    head = item.get("head") or {}
    base = item.get("base") or {}
    user = item.get("user") or {}
    head_repo = (head.get("repo") or {}).get("full_name") or ""
    base_repo = (base.get("repo") or {}).get("full_name") or ""
    return {
        "number": int(item.get("number") or 0),
        "title": item.get("title") or "",
        "body": item.get("body") or "",
        "head_ref": head.get("ref") or "",
        "head_sha": head.get("sha") or "",
        "base_ref": base.get("ref") or "",
        "is_cross_repo": bool(head_repo and base_repo and head_repo != base_repo),
        "draft": bool(item.get("draft")),
        "author": user.get("login") or "",
        "labels": [lb.get("name", "") for lb in item.get("labels") or []],
        "url": item.get("html_url") or "",
        "updated_at": item.get("updated_at"),
        "created_at": item.get("created_at"),
    }


def _pr_summary_from_gh(item: dict[str, Any]) -> dict[str, Any]:
    author = item.get("author") or {}
    return {
        "number": int(item.get("number") or 0),
        "title": item.get("title") or "",
        "body": item.get("body") or "",
        "head_ref": item.get("headRefName") or "",
        "head_sha": item.get("headRefOid") or "",
        "base_ref": item.get("baseRefName") or "",
        "is_cross_repo": bool(item.get("isCrossRepository")),
        "draft": bool(item.get("isDraft")),
        "author": author.get("login") or "",
        "labels": [lb.get("name", "") for lb in item.get("labels") or []],
        "url": item.get("url") or "",
        "updated_at": item.get("updatedAt"),
        "created_at": item.get("createdAt"),
    }


def list_open_prs(repo_root: Path, per_page: int = 50) -> list[dict[str, Any]]:
    """列出 OPEN PR（含 Draft）。优先 REST + ETag，304 复用缓存。"""
    slug = _repo_slug(repo_root)
    if slug is not None:
        data = _rest_get(
            repo_root,
            f"/repos/{slug[0]}/{slug[1]}/pulls?state=open&per_page={per_page}",
        )
        if isinstance(data, list):
            return [
                _pr_summary_from_rest(it) for it in data if isinstance(it, dict)
            ]
    res = run_gh(
        [
            "pr", "list", "--state", "open", "--limit", str(per_page),
            "--json",
            "number,title,body,isDraft,headRefName,headRefOid,baseRefName,author,labels,url,"
            "updatedAt,createdAt,isCrossRepository",
        ],
        cwd=repo_root,
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return []
    try:
        raw = json.loads(res.stdout)
    except json.JSONDecodeError:
        return []
    return [_pr_summary_from_gh(it) for it in raw if isinstance(it, dict)]


def get_pr_files(repo_root: Path, pr_number: int) -> list[dict[str, Any]]:
    """读取 PR 改动文件清单；用于确定性硬门禁预检（不 checkout、不执行代码）。"""
    slug = _repo_slug(repo_root)
    if slug is not None:
        data = _rest_get(
            repo_root,
            f"/repos/{slug[0]}/{slug[1]}/pulls/{int(pr_number)}/files?per_page=100",
        )
        if isinstance(data, list):
            return [
                {
                    "filename": it.get("filename") or "",
                    "previous_filename": str(it.get("previous_filename") or ""),
                    "status": it.get("status") or "",
                    "additions": int(it.get("additions") or 0),
                    "deletions": int(it.get("deletions") or 0),
                    "changes": int(it.get("changes") or 0),
                }
                for it in data
                if isinstance(it, dict)
            ]
    # REST 不可用时退回 gh api（同样保留 previous_filename，覆盖改名）。
    res = run_gh(
        ["api", f"repos/{{owner}}/{{repo}}/pulls/{int(pr_number)}/files?per_page=100"],
        cwd=repo_root,
        check=False,
    )
    if res.returncode == 0 and res.stdout.strip():
        try:
            data = json.loads(res.stdout)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, list):
            return [
                {
                    "filename": it.get("filename") or it.get("path") or "",
                    "previous_filename": str(it.get("previous_filename") or ""),
                    "status": it.get("status") or "",
                    "additions": int(it.get("additions") or 0),
                    "deletions": int(it.get("deletions") or 0),
                    "changes": int(it.get("changes") or 0),
                }
                for it in data
                if isinstance(it, dict)
            ]
    res = run_gh(
        ["pr", "view", str(int(pr_number)), "--json", "files"],
        cwd=repo_root,
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return []
    try:
        raw = json.loads(res.stdout).get("files") or []
    except json.JSONDecodeError:
        return []
    return [
        {
            "filename": it.get("path") or it.get("filename") or "",
            "previous_filename": str(it.get("previous_filename") or ""),
            "status": "",
            "additions": int(it.get("additions") or 0),
            "deletions": int(it.get("deletions") or 0),
            "changes": int(it.get("additions") or 0) + int(it.get("deletions") or 0),
        }
        for it in raw
        if isinstance(it, dict)
    ]


def get_pr_diff(repo_root: Path, pr_number: int) -> str:
    """读取 PR unified diff 文本；调用方负责按 max_diff_chars 截断。"""
    res = run_gh(["pr", "diff", str(int(pr_number))], cwd=repo_root, check=False)
    return (res.stdout or "") if res.returncode == 0 else ""


def post_pr_comment(repo_root: Path, pr_number: int, body: str) -> None:
    run_gh(["pr", "comment", str(int(pr_number)), "--body", body], cwd=repo_root, check=False)


def set_pr_triage_label(
    repo_root: Path,
    pr_number: int,
    verdict: str,
    current_labels: list[str],
) -> None:
    """互斥地设置 triage 状态标签；保留人工的 triage:skip。"""
    target = TRIAGE_VERDICT_LABELS.get(verdict)
    if not target:
        return
    to_remove = [
        lb for lb in current_labels if lb in TRIAGE_STATUS_LABELS and lb != target
    ]
    cmd = ["pr", "edit", str(int(pr_number))]
    for lb in to_remove:
        cmd.extend(["--remove-label", lb])
    if target not in current_labels:
        cmd.extend(["--add-label", target])
    if len(cmd) > 3:
        run_gh(cmd, cwd=repo_root, check=False)


# `gh` 对已删除/已转移的 Issue 的稳定报错特征（GraphQL 404）。
# 只匹配"Issue 不存在"，绝不把仓库不可访问等全局故障误判为单条 Issue 被删除。
_MISSING_ISSUE_MARKERS = (
    "could not resolve to an issue",
    "issue not found",
    "no issue found",
)


def _looks_like_missing_issue(stderr: str | None) -> bool:
    text = (stderr or "").lower()
    return any(marker in text for marker in _MISSING_ISSUE_MARKERS)


def _synthetic_issue_detail(issue_number: int, state: str, *, missing: bool) -> dict[str, Any]:
    """构造 `gh issue view` 失败时的合成详情，供上层按状态统一处理。"""
    return {
        "number": issue_number,
        "state": state,
        "title": "",
        "body": "",
        "labels": [],
        "assignees": [],
        "comments": [],
        "updatedAt": None,
        "missing": missing,
    }


def get_issue_detail(repo_root: Path, issue_number: int) -> dict[str, Any]:
    """读取 Issue 详情；已删除/不存在的 Issue 以 `CLOSED` 合成态返回，避免中断 tick。

    `gh` 非零退出不再抛 `CalledProcessError`：
    - 明确"Issue 不存在"（删除/转移）-> 合成 `state=CLOSED, missing=True`，
      上层据此回收陈旧任务行；
    - 其他瞬时故障（网络、鉴权、仓库不可访问）-> 合成 `state=UNKNOWN`，
      上层跳过本轮处理，绝不误标为 CLOSED。
    """
    res = run_gh(
        [
            "issue", "view", str(issue_number),
            "--json", "number,state,title,body,labels,assignees,comments,updatedAt",
        ],
        cwd=repo_root,
        check=False,
    )
    if res.returncode != 0:
        if _looks_like_missing_issue(res.stderr):
            return _synthetic_issue_detail(issue_number, "CLOSED", missing=True)
        return _synthetic_issue_detail(issue_number, "UNKNOWN", missing=False)
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError:
        # 返回内容不可解析时按瞬时故障处理，避免把任务误判为已关闭。
        return _synthetic_issue_detail(issue_number, "UNKNOWN", missing=False)


def latest_non_bot_comment_ts(
    issue_detail: dict[str, Any],
    trusted_users: list[str] | None = None,
    review_bots: list[str] | None = None,
    bot_login: str = "",
) -> tuple[int, str]:
    """获取最近一条受信任人工评论的时间戳与正文（用于宽限期回复或人工拍板意见）。

    公开仓中任何路人都能评论：只采信 authorAssociation / trusted_users / Review Bot。
    """
    bot = bot_login.strip().lstrip("@").lower()
    latest_ts = 0
    latest_body = ""
    for c in issue_detail.get("comments", []):
        body = c.get("body", "")
        # 仅精确匹配状态机元数据，不误伤正文里提到 "fsm:" 的正常评论。
        if "<!-- claimd-fsm:" in body:
            continue
        author = (c.get("author") or {}).get("login", "")
        if bot and (author or "").strip().lower() == bot:
            continue
        if not is_trusted_actor(author, c.get("authorAssociation"), trusted_users, review_bots):
            continue
        ts = parse_iso_ts(c.get("createdAt"))
        if ts >= latest_ts:
            latest_ts = ts
            latest_body = body
    return latest_ts, latest_body


def list_failed_base_runs(repo_root: Path, base_branch: str = "main") -> list[dict[str, Any]]:
    slug = _repo_slug(repo_root) if _gh_token(repo_root) else None
    if slug is not None:
        data = _rest_get(
            repo_root,
            f"/repos/{slug[0]}/{slug[1]}/actions/runs"
            f"?branch={urllib.parse.quote(base_branch)}&status=failure&per_page=5",
        )
        if isinstance(data, dict) and isinstance(data.get("workflow_runs"), list):
            return [
                {
                    "databaseId": run.get("id"),
                    "workflowName": run.get("name") or "",
                    "headSha": run.get("head_sha") or "",
                    "url": run.get("html_url") or "",
                    "createdAt": run.get("created_at") or "",
                }
                for run in data["workflow_runs"]
            ]
    res = run_gh(
        [
            "run", "list",
            "--branch", base_branch,
            "--status", "failure",
            "--limit", "5",
            "--json", "databaseId,workflowName,headSha,url,createdAt",
        ],
        cwd=repo_root,
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return []
    return json.loads(res.stdout)


def list_latest_base_runs(
    repo_root: Path,
    base_branch: str = "main",
    limit: int = 20,
) -> list[dict[str, Any]]:
    """最近若干条 base 分支 completed run（新→旧），用于判断某 workflow 是否已被更晚的绿跑取代。"""
    slug = _repo_slug(repo_root) if _gh_token(repo_root) else None
    if slug is not None:
        data = _rest_get(
            repo_root,
            f"/repos/{slug[0]}/{slug[1]}/actions/runs"
            f"?branch={urllib.parse.quote(base_branch)}&status=completed&per_page={limit}",
        )
        if isinstance(data, dict) and isinstance(data.get("workflow_runs"), list):
            return [
                {
                    "databaseId": run.get("id"),
                    "workflowName": run.get("name") or "",
                    "conclusion": run.get("conclusion") or "",
                    "headSha": run.get("head_sha") or "",
                    "url": run.get("html_url") or "",
                    "createdAt": run.get("created_at") or "",
                }
                for run in data["workflow_runs"]
            ]
    res = run_gh(
        [
            "run", "list",
            "--branch", base_branch,
            "--status", "completed",
            "--limit", str(limit),
            "--json", "databaseId,workflowName,conclusion,headSha,url,createdAt",
        ],
        cwd=repo_root,
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return []
    return json.loads(res.stdout)


@dataclass(frozen=True)
class FailedRunLog:
    """Result of fetching a failed Actions run log; never treats CLI errors as log text."""

    ok: bool
    fingerprint: str = ""
    tail: str = ""
    error: str = ""


@dataclass(frozen=True)
class FailedCheckLogs:
    """Aggregated logs for failed PR checks; ok is False if any log is unavailable."""

    ok: bool
    markdown: str = ""
    errors: tuple[str, ...] = ()


def fetch_failed_run_tail(repo_root: Path, run_id: int, max_chars: int = 4000) -> FailedRunLog:
    res = run_gh(
        ["run", "view", str(run_id), "--log-failed"],
        cwd=repo_root,
        check=False,
        timeout_sec=GH_LOG_FETCH_TIMEOUT_SEC,
    )
    if res.returncode != 0:
        error = _sanitize_gh_error(res.stderr or "") or f"gh exited with status {res.returncode}"
        return FailedRunLog(ok=False, error=error)
    raw = (res.stdout or "").strip()
    if not raw:
        return FailedRunLog(ok=False, error="gh run view returned no failure log output")
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    # 提取稳定指纹：去除时间戳与动态内存地址
    sig_lines = []
    for ln in lines[:15]:
        cleaned = re.sub(r"\d{4}-\d{2}-\d{2}T[\d:.]+Z", "", ln)
        cleaned = re.sub(r"0x[0-9a-fA-F]+", "0xADDR", cleaned)
        sig_lines.append(cleaned.strip())
    sig_source = "\n".join(sig_lines) or f"run-{run_id}"
    fp = hashlib.sha256(sig_source.encode("utf-8")).hexdigest()[:12]
    tail = "\n".join(lines[-80:])[-max_chars:]
    return FailedRunLog(ok=True, fingerprint=fp, tail=tail)


def count_open_ci_issues(repo_root: Path) -> int:
    items = _rest_list_issues(repo_root, "ci-broken", per_page=100)
    if items is not None:
        return len(items)
    res = run_gh(
        ["issue", "list", "--state", "open", "--label", "ci-broken", "--json", "number"],
        cwd=repo_root,
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return 0
    return len(json.loads(res.stdout))


PR_STATUS_QUERY = """
query($owner: String!, $name: String!, $prNumber: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $prNumber) {
      state
      isDraft
      headRefOid
      url
      author { login }
      commits(last: 1) {
        nodes {
          commit {
            oid
            pushedDate
            committedDate
            statusCheckRollup {
              state
              contexts(first: 100) {
                nodes {
                  __typename
                  ... on CheckRun {
                    name
                    status
                    conclusion
                    detailsUrl
                  }
                  ... on StatusContext {
                    context
                    state
                    targetUrl
                  }
                }
              }
            }
          }
        }
      }
      reviews(last: 20) {
        nodes {
          author { login }
          authorAssociation
          state
          body
          submittedAt
          commit { oid }
        }
      }
      reviewThreads(first: 50) {
        nodes {
          isResolved
          isOutdated
          comments(first: 10) {
            nodes {
              author { login }
              authorAssociation
              body
              path
              line
            }
          }
        }
      }
    }
  }
}
"""


def get_repo_owner_name(repo_root: Path) -> tuple[str, str]:
    res = run_gh(["repo", "view", "--json", "owner,name"], cwd=repo_root)
    data = json.loads(res.stdout)
    return data["owner"]["login"], data["name"]


def inspect_pr_status(
    repo_root: Path,
    pr_number: int,
    review_bots: list[str] | None = None,
    trusted_users: list[str] | None = None,
) -> dict[str, Any]:
    """Aggregate merge state, current-head checks, and trusted AI-review feedback.

    公开仓里任何人都能提交 Review/评论：只采信 authorAssociation 可信的发言，
    防止攻击者用评论内容向 Agent 注入指令。
    """
    owner, name = get_repo_owner_name(repo_root)
    res = run_gh(
        [
            "api", "graphql",
            "-f", f"query={PR_STATUS_QUERY}",
            "-F", f"owner={owner}",
            "-F", f"name={name}",
            "-F", f"prNumber={pr_number}",
        ],
        cwd=repo_root,
    )
    pr = json.loads(res.stdout)["data"]["repository"]["pullRequest"]
    head_sha = pr["headRefOid"]
    commit_nodes = pr["commits"]["nodes"]
    commit_node = commit_nodes[0]["commit"] if commit_nodes else {}
    pushed_ts = parse_iso_ts(commit_node.get("pushedDate") or commit_node.get("committedDate"))

    rollup = commit_node.get("statusCheckRollup")
    checks_pending = False
    failed_checks: list[dict[str, str]] = []

    if rollup is None:
        # 刚推送尚未注册 Workflow 时视为 Pending（60 秒保护窗）
        now_ts = int(datetime.now(timezone.utc).timestamp())
        if not pushed_ts or now_ts - pushed_ts < 60:
            checks_pending = True
    else:
        for ctx in rollup.get("contexts", {}).get("nodes", []):
            typename = ctx.get("__typename")
            if typename == "CheckRun":
                if ctx.get("status") != "COMPLETED":
                    checks_pending = True
                elif ctx.get("conclusion") in (
                    "FAILURE", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"
                ):
                    failed_checks.append(
                        {"name": ctx.get("name", "check"), "url": ctx.get("detailsUrl", "")}
                    )
            elif typename == "StatusContext":
                st = ctx.get("state")
                if st in ("EXPECTED", "PENDING"):
                    checks_pending = True
                elif st in ("FAILURE", "ERROR"):
                    failed_checks.append(
                        {"name": ctx.get("context", "status"), "url": ctx.get("targetUrl", "")}
                    )

    # Track reviews for the exact head SHA and collect unresolved feedback.
    effective_bots = ["coderabbitai"] if review_bots is None else review_bots
    bot_prefixes = [item.strip().lower() for item in effective_bots if item and item.strip()]
    # 空列表语义 = 未配置任何 Review Bot：视为已满足，避免永久等待。
    review_bots_seen_head = not bot_prefixes
    review_summaries: list[str] = []
    for rv in pr.get("reviews", {}).get("nodes", []):
        author = (rv.get("author") or {}).get("login", "")
        rv_oid = (rv.get("commit") or {}).get("oid")
        if (
            any(author.lower().startswith(prefix) for prefix in bot_prefixes)
            and rv_oid == head_sha
        ):
            review_bots_seen_head = True
        if not is_trusted_actor(
            author, rv.get("authorAssociation"), trusted_users, bot_prefixes
        ):
            continue
        if rv_oid == head_sha and rv.get("state") == "CHANGES_REQUESTED":
            review_summaries.append(f"[{author} CHANGES_REQUESTED]:\n{rv.get('body', '').strip()}")

    unresolved_threads: list[str] = []
    for th in pr.get("reviewThreads", {}).get("nodes", []):
        if th.get("isResolved") or th.get("isOutdated"):
            continue
        raw_comments = th.get("comments", {}).get("nodes", [])
        if not raw_comments:
            continue
        comments = [
            c for c in raw_comments
            if is_trusted_actor(
                (c.get("author") or {}).get("login", ""),
                c.get("authorAssociation"),
                trusted_users,
                bot_prefixes,
            )
        ]
        # 整条 Thread 全为路人评论时整体忽略，绝不写入 Prompt。
        if not comments:
            continue
        first = comments[0]
        author = (first.get("author") or {}).get("login", "")
        path = first.get("path", "unknown")
        line = first.get("line") or "?"
        snippet = "\n---\n".join(
            f"@{ (c.get('author') or {}).get('login', 'reviewer') }: {c.get('body', '').strip()}"
            for c in comments
        )
        unresolved_threads.append(f"File `{path}:{line}` (opened by @{author}):\n{snippet}")

    return {
        "state": pr["state"],                 # OPEN | CLOSED | MERGED
        "is_draft": pr["isDraft"],
        "url": pr["url"],
        "head_sha": head_sha,
        "pushed_ts": pushed_ts,
        "checks_pending": checks_pending,
        "failed_checks": failed_checks,
        "review_bots_seen_head": review_bots_seen_head,
        "actionable_feedback": review_summaries + unresolved_threads,
    }


def fetch_failed_check_logs(repo_root: Path, failed_checks: list[dict[str, str]]) -> FailedCheckLogs:
    """拉取全部失败检查的日志；任一检查没有有效日志即整轮不可用。"""
    chunks: list[str] = []
    seen_runs: set[str] = set()
    for chk in failed_checks:
        name = chk.get("name") or "check"
        url = chk.get("url", "")
        m = re.search(r"/actions/runs/(\d+)", url)
        if not m:
            error = f"check `{name}` has no GitHub Actions run id (url={url or 'missing'})"
            return FailedCheckLogs(ok=False, errors=(error,))

        run_id = m.group(1)
        if run_id in seen_runs:
            chunks.append(f"### Failed Check `{name}`\nURL: {url}")
            continue

        seen_runs.add(run_id)
        fetched = fetch_failed_run_tail(repo_root, int(run_id), max_chars=3500)
        if not fetched.ok:
            error = f"check `{name}` (run {run_id}): {fetched.error or 'no failure log available'}"
            return FailedCheckLogs(ok=False, errors=(error,))
        chunks.append(f"### Failed Check `{name}` (Run {run_id})\n```\n{fetched.tail}\n```")
    return FailedCheckLogs(ok=True, markdown="\n\n".join(chunks))
