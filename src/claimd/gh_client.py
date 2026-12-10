from __future__ import annotations
import hashlib
import json
import re
import subprocess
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
    "bug": "D73A4A",
    "ci-broken": "B60205",
    "needs_proposal": "EDEDED",
    "allow:large-diff": "C2E0C6",
    "allow:docs": "C2E0C6",
    "allow:nix": "C2E0C6",
}


def run_gh(args: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["gh", *args],
        cwd=cwd,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=check,
    )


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


def get_issue_detail(repo_root: Path, issue_number: int) -> dict[str, Any]:
    res = run_gh(
        [
            "issue", "view", str(issue_number),
            "--json", "number,state,title,body,labels,assignees,comments,updatedAt",
        ],
        cwd=repo_root,
    )
    return json.loads(res.stdout)


def latest_non_bot_comment_ts(issue_detail: dict[str, Any]) -> tuple[int, str]:
    """获取最近一条非 L0 状态机评论的时间戳与正文（用于检测宽限期回复或人工拍板意见）"""
    latest_ts = 0
    latest_body = ""
    for c in issue_detail.get("comments", []):
        body = c.get("body", "")
        if "fsm:" in body:
            continue
        ts = parse_iso_ts(c.get("createdAt"))
        if ts >= latest_ts:
            latest_ts = ts
            latest_body = body
    return latest_ts, latest_body


def list_failed_base_runs(repo_root: Path, base_branch: str = "main") -> list[dict[str, Any]]:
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


def fetch_failed_run_tail(repo_root: Path, run_id: int, max_chars: int = 4000) -> tuple[str, str]:
    res = run_gh(["run", "view", str(run_id), "--log-failed"], cwd=repo_root, check=False)
    raw = (res.stdout or res.stderr or "").strip()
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
    return fp, tail


def count_open_ci_issues(repo_root: Path) -> int:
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
    repo_root: Path, pr_number: int, review_bots: list[str] | None = None
) -> dict[str, Any]:
    """Aggregate merge state, current-head checks, and configured AI review bots."""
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
        if pushed_ts is None or now_ts - pushed_ts < 60:
            checks_pending = True
    else:
        for ctx in rollup.get("contexts", {}).get("nodes", []):
            typename = ctx.get("__typename")
            if typename == "CheckRun":
                if ctx.get("status") != "COMPLETED":
                    checks_pending = True
                elif ctx.get("conclusion") in (
                    "FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"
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
    bot_prefixes = [item.lower() for item in (review_bots or ["coderabbitai"])]
    review_bots_seen_head = False
    review_summaries: list[str] = []
    for rv in pr.get("reviews", {}).get("nodes", []):
        author = (rv.get("author") or {}).get("login", "").lower()
        rv_oid = (rv.get("commit") or {}).get("oid")
        if any(author.startswith(prefix) for prefix in bot_prefixes) and rv_oid == head_sha:
            review_bots_seen_head = True
        if rv_oid == head_sha and rv.get("state") == "CHANGES_REQUESTED":
            review_summaries.append(f"[{author} CHANGES_REQUESTED]:\n{rv.get('body', '').strip()}")

    unresolved_threads: list[str] = []
    for th in pr.get("reviewThreads", {}).get("nodes", []):
        if th.get("isResolved") or th.get("isOutdated"):
            continue
        comments = th.get("comments", {}).get("nodes", [])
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


def fetch_failed_check_logs(repo_root: Path, failed_checks: list[dict[str, str]]) -> str:
    """从 detailsUrl 中提取 GitHub Actions run_id 并拉取失败日志尾部"""
    chunks: list[str] = []
    seen_runs: set[str] = set()
    for chk in failed_checks:
        url = chk.get("url", "")
        m = re.search(r"/actions/runs/(\d+)", url)
        if m and m.group(1) not in seen_runs:
            run_id = m.group(1)
            seen_runs.add(run_id)
            _, tail = fetch_failed_run_tail(repo_root, int(run_id), max_chars=3500)
            chunks.append(f"### Failed Check `{chk['name']}` (Run {run_id})\n```\n{tail}\n```")
        else:
            chunks.append(f"### Failed Check `{chk['name']}`\nURL: {url}")
    return "\n\n".join(chunks)
