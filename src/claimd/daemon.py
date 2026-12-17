from __future__ import annotations
import argparse
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .multi import WorkerBudget

from .config import Config, load_config
from .db import TaskStore, is_pgid_alive, kill_worker_pgid
from .gh_client import (
    assign_issue,
    count_open_ci_issues,
    ensure_labels,
    extract_allow_flags,
    format_maintainer_cc,
    has_human_assignee,
    fetch_failed_check_logs,
    fetch_failed_run_tail,
    get_issue_detail,
    inspect_pr_status,
    latest_non_bot_comment_ts,
    list_claim_ready_issues,
    list_open_prs,
    list_latest_base_runs,
    parse_iso_ts,
    post_fsm_comment,
    request_pr_reviewers,
    run_gh,
    set_issue_status_label,
)
from .triage import is_internal_pr, run_pr_triage
from .worker import build_headless_env, cleanup_worktree, run_cmd

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"
_MANAGED_HANDLER_ATTR = "_claimd_rotating_handler"

logging.basicConfig(
    level=logging.INFO,
    format=LOG_FORMAT,
)
log = logging.getLogger("claimd.l0")

# (issue_number, head_sha) -> 连续因 CI 失败日志不可用而跳过自动修复的次数。
# 只用于诊断；日志恢复或 head 变化后清零，进程重启后从头计数。
_log_fetch_skip_streaks: dict[tuple[int, str], int] = {}


def reset_log_fetch_skip_streaks() -> None:
    _log_fetch_skip_streaks.clear()


def close_managed_log_handlers(logger: logging.Logger | None = None) -> None:
    """Detach and close any RotatingFileHandler previously installed by claimd."""
    target = logger or log
    for handler in list(target.handlers):
        if getattr(handler, _MANAGED_HANDLER_ATTR, False):
            target.removeHandler(handler)
            try:
                handler.flush()
            finally:
                handler.close()


def configure_logging(
    cfg: Config, logger: logging.Logger | None = None
) -> RotatingFileHandler | None:
    """Attach an optional rotating file handler while keeping stderr output intact."""
    target = logger or log
    close_managed_log_handlers(target)
    if cfg.log_file is None:
        return None
    cfg.log_file.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        cfg.log_file,
        maxBytes=cfg.log_max_bytes,
        backupCount=cfg.log_backup_count,
        encoding="utf-8",
    )
    handler.setLevel(logging.INFO)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    setattr(handler, _MANAGED_HANDLER_ATTR, True)
    target.addHandler(handler)
    return handler


def prepare_fresh_worktree(
    cfg: Config,
    store: TaskStore,
    issue_num: int,
    wt_path: Path,
    branch: str,
) -> int:
    """Create an isolated worktree from the latest configured base branch."""
    slot = store.allocate_worker_slot(cfg.max_concurrent_workers) if store is not None else 0
    if store is not None:
        store.update_fields(issue_num, worker_slot=slot)
        store.set_phase(issue_num, "preparing", f"worktree {branch}")
    for old_wt in cfg.worktree_root.glob(f"issue-{issue_num}-e*"):
        cleanup_worktree(cfg.repo_root, old_wt)
    run_cmd(["git", "fetch", "origin", cfg.base_branch], cwd=cfg.repo_root)
    run_cmd(
        ["git", "worktree", "add", "-B", branch, str(wt_path), cfg.base_ref],
        cwd=cfg.repo_root,
    )
    if cfg.worktree_init_cmd:
        run_cmd(
            cfg.worktree_init_cmd,
            cwd=wt_path,
            env=build_headless_env(cfg, slot),
            shell=True,
        )
    return slot


def spawn_worker(
    cfg: Config,
    store: TaskStore,
    issue_num: int,
    epoch: int,
    action: str,
    slot: int | None = None,
) -> None:
    if slot is None:
        slot = store.allocate_worker_slot(cfg.max_concurrent_workers)
    store.update_fields(issue_num, worker_slot=slot)
    log_path = cfg.logs_dir / f"issue-{issue_num}-e{epoch}-{action}.log"
    popen_kwargs: dict[str, int | bool] = (
        {"start_new_session": True}
        if os.name != "nt"
        else {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    )
    with open(log_path, "a", encoding="utf-8") as log_fh:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m", "claimd.worker",
                "--action", action,
                "--issue", str(issue_num),
                "--epoch", str(epoch),
            ],
            cwd=cfg.repo_root,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            **popen_kwargs,
        )
    store.update_fields(issue_num, worker_pgid=proc.pid, worker_slot=slot)
    log.info("Spawned worker action=%s issue=#%d epoch=%d pgid=%d", action, issue_num, epoch, proc.pid)


def get_worktree_last_activity_ts(wt_path: Path) -> int:
    if not wt_path.exists():
        return 0
    res = run_cmd(["git", "log", "-1", "--format=%ct"], cwd=wt_path, check=False)
    commit_ts = int(res.stdout.strip()) if res.returncode == 0 and res.stdout.strip().isdigit() else 0
    return commit_ts


# ---------------------------------------------------------------------------
# 1. main CI 红灯自动建单（指纹去重 + 全局熔断）
# ---------------------------------------------------------------------------
def scan_main_ci_failures(cfg: Config, store: TaskStore, dry_run: bool = False) -> None:
    now = time.time()
    lookback_before = now - cfg.ci_lookback_hours * 3600
    latest_runs = list_latest_base_runs(cfg.repo_root, cfg.base_branch)
    latest_by_workflow: dict[str, dict] = {}
    for run in latest_runs:  # gh 返回新→旧：首条即该 workflow 最近一次 completed run
        latest_by_workflow.setdefault(run.get("workflowName", "CI"), run)

    for wf_name, r in latest_by_workflow.items():
        # 最新一次已成功：更早的历史 failure 已被绿跑取代，不再建单。
        if r.get("conclusion") == "success":
            continue
        if r.get("conclusion") != "failure":
            continue
        created_ts = parse_iso_ts(r.get("createdAt"))
        if created_ts is not None and created_ts < lookback_before:
            continue  # 历史陈旧失败不自动开单，避免首次启用时批量刷单
        run_id = int(r["databaseId"])
        fetched = fetch_failed_run_tail(cfg.repo_root, run_id)
        if not fetched.ok:
            log.warning(
                "Main CI workflow %s run %d failure logs unavailable (%s); "
                "skipping incident handling this tick",
                wf_name,
                run_id,
                fetched.error or "unknown error",
            )
            continue
        fp = fetched.fingerprint
        log_tail = fetched.tail
        full_fp = f"{wf_name}:{fp}"

        row = store.conn.execute(
            "SELECT issue_number, last_run_id FROM ci_incidents WHERE fingerprint = ?",
            (full_fp,),
        ).fetchone()

        if row:
            issue_num = row["issue_number"]
            if row["last_run_id"] != run_id and not dry_run:
                detail = get_issue_detail(cfg.repo_root, issue_num)
                if detail.get("state") == "OPEN":
                    run_gh(
                        ["issue", "comment", str(issue_num), "--body", f"🔁 同指纹 `main` CI 再次失败：{r['url']}"],
                        cwd=cfg.repo_root,
                        check=False,
                    )
                    store.conn.execute(
                        "UPDATE ci_incidents SET last_run_id = ? WHERE fingerprint = ?",
                        (run_id, full_fp),
                    )
                    continue
                if detail.get("state") not in ("OPEN", "CLOSED"):
                    # 瞬时故障：保留原 incident 记录，避免重复开单。
                    continue
            else:
                continue

        if count_open_ci_issues(cfg.repo_root) >= cfg.max_open_ci_issues:
            log.warning("Open ci-broken issues reached circuit breaker (%d), skip auto-create", cfg.max_open_ci_issues)
            return

        if dry_run:
            log.info("[DryRun] Would create CI failure issue for %s (run %d)", full_fp, run_id)
            continue

        init_status = "status:claim-ready" if cfg.auto_claim_ci_issues else "status:triage"
        title = f"[CI Broken] {wf_name} failed on {cfg.base_branch} ({fp})"
        body = (
            f"检测到 `main` 分支 CI 失败（指纹 `ci-fp:{full_fp}`）\n"
            f"- Workflow: `{wf_name}`\n"
            f"- Commit: `{r.get('headSha', '')}`\n"
            f"- Run URL: {r.get('url', '')}\n\n"
            f"### 失败日志尾部\n```\n{log_tail}\n```"
        )
        out = run_gh(
            [
                "issue", "create",
                "--label", f"bug,ci-broken,{init_status}",
                "--title", title,
                "--body", body,
            ],
            cwd=cfg.repo_root,
        ).stdout.strip()
        created_num = int(out.rstrip("/").split("/")[-1])
        store.conn.execute(
            "INSERT OR REPLACE INTO ci_incidents (fingerprint, issue_number, last_run_id, created_at) VALUES (?, ?, ?, ?)",
            (full_fp, created_num, run_id, int(time.time())),
        )
        log.info("Created CI incident issue #%d for fingerprint %s", created_num, full_fp)


def pause_for_human_takeover(
    cfg: Config,
    store: TaskStore,
    t,
    detail: dict,
    dry_run: bool = False,
) -> bool:
    """人工 Assignee 出现时暂停自动化，但保留 Worktree 与未提交现场。"""
    humans = has_human_assignee(detail, cfg.bot_github_login)
    if not humans:
        return False
    if dry_run:
        log.info("[DryRun] Would pause issue #%d for human assignee @%s", t["issue_number"], humans[0])
        return True
    kill_worker_pgid(t["worker_pgid"])
    now = int(time.time())
    store.update_fields(
        t["issue_number"],
        status="NEEDS_DECISION",
        worker_pgid=None,
        needs_decision_at=now,
    )
    store.set_phase(t["issue_number"], "needs_decision", f"human assignee @{humans[0]}")
    set_issue_status_label(cfg.repo_root, t["issue_number"], "status:needs-decision")
    post_fsm_comment(
        cfg.repo_root,
        t["issue_number"],
        f"⏸️ **检测到开发者 @{humans[0]} 已指派接管该 Issue，服务器自动化会话已暂停让路**。"
        "如需交回自动化继续推进，请取消指派并移除 status:needs-decision 标签。",
        {"event": "human_takeover", "epoch": t["epoch"]},
    )
    return True


def scan_housekeeping(cfg: Config, dry_run: bool = False) -> None:
    """清理过期日志并修剪失效 Worktree 元数据；Dry-Run 不做任何写操作。"""
    cutoff = time.time() - cfg.log_retention_days * 86400
    active_log_file = cfg.log_file.resolve() if cfg.log_file is not None else None
    for path in cfg.logs_dir.glob("*.log"):
        if active_log_file is not None and path.resolve() == active_log_file:
            continue
        try:
            expired = path.is_file() and path.stat().st_mtime < cutoff
        except OSError:
            continue
        if not expired:
            continue
        log.info("%s expired log %s", "[DryRun] Would remove" if dry_run else "Removing", path)
        if not dry_run:
            path.unlink(missing_ok=True)
    if dry_run:
        log.info("[DryRun] Would run git worktree prune")
    else:
        run_cmd(["git", "worktree", "prune"], cwd=cfg.repo_root, check=False)


# ---------------------------------------------------------------------------
# 2. 租约巡检：Claimed -> Warned -> 宽限期恢复 或 强杀接管
# ---------------------------------------------------------------------------
def scan_active_leases(
    cfg: Config, store: TaskStore, dry_run: bool = False, budget: "WorkerBudget | None" = None
) -> None:
    now = int(time.time())
    tasks = store.list_by_statuses(("CLAIMED", "WARNED"))

    for t in tasks:
        issue_num = t["issue_number"]
        wt_path = Path(t["worktree_path"])
        detail = get_issue_detail(cfg.repo_root, issue_num)
        if detail.get("state") == "CLOSED":
            # 真实关闭或已删除/不存在的 Issue：回收 Worktree 并清理陈旧任务行。
            if not dry_run:
                kill_worker_pgid(t["worker_pgid"])
                cleanup_worktree(cfg.repo_root, wt_path)
                store.update_fields(issue_num, status="CLOSED", worker_pgid=None)
                store.set_phase(issue_num, "done", "issue closed")
            continue
        if detail.get("state") != "OPEN":
            # 瞬时 gh 故障（网络/鉴权）不应被误判为关闭，跳过本轮即可。
            log.warning(
                "Issue #%d detail unavailable (state=%s); skipping lease check this tick",
                issue_num,
                detail.get("state"),
            )
            continue
        if pause_for_human_takeover(cfg, store, t, detail, dry_run):
            continue

        commit_ts = get_worktree_last_activity_ts(wt_path)
        comment_ts, _ = latest_non_bot_comment_ts(
            detail,
            trusted_users=cfg.trusted_users,
            review_bots=cfg.review_bots,
            bot_login=cfg.bot_github_login,
        )
        latest_activity = max(commit_ts, comment_ts)

        if t["status"] == "CLAIMED":
            # 重启/崩溃遗留：worker PGID 已死时立刻回收，避免卡满 90 分钟租约。
            pgid = t["worker_pgid"]
            claimed_at = int(t["claimed_at"] or 0)
            if pgid is not None and not is_pgid_alive(pgid) and now - claimed_at >= 30:
                if dry_run:
                    log.info(
                        "[DryRun] Would release stale CLAIMED lease for issue #%d (PGID %s dead)",
                        issue_num,
                        pgid,
                    )
                    continue
                log.warning(
                    "Issue #%d worker PGID %s is no longer alive; releasing stale CLAIMED lease",
                    issue_num,
                    pgid,
                )
                store.update_fields(issue_num, status="RELEASED", worker_pgid=None)
                store.set_phase(issue_num, "", "stale lease released")
                if detail.get("state") == "OPEN":
                    set_issue_status_label(cfg.repo_root, issue_num, "status:claim-ready")
                continue

            # 若有新提交或评论活跃，顺延软租约
            if latest_activity > t["claimed_at"] and latest_activity + cfg.lease_duration_sec > t["lease_until"]:
                if not dry_run:
                    store.update_fields(issue_num, lease_until=latest_activity + cfg.lease_duration_sec)
                continue

            if now > t["lease_until"]:
                log.warning("Issue #%d lease expired (90m), entering WARNED (30m grace)", issue_num)
                if not dry_run:
                    takeover_at = now + cfg.grace_duration_sec
                    store.update_fields(issue_num, status="WARNED", warned_at=now, takeover_at=takeover_at)
                    set_issue_status_label(cfg.repo_root, issue_num, "status:warned")
                    post_fsm_comment(
                        cfg.repo_root,
                        issue_num,
                        "⏰ **90 分钟软租约已到期且无新提交（`Warned`）**：进入 30 分钟宽限期，若仍无进展将强杀旧会话并由新会话接管。",
                        {"event": "warned", "epoch": t["epoch"], "takeover_at": takeover_at},
                    )

        elif t["status"] == "WARNED":
            warned_at = t["warned_at"] or t["lease_until"]
            # 宽限期内原持有者回复或产生新提交 -> 恢复为 Claimed
            if latest_activity > warned_at:
                log.info("Issue #%d detected activity during grace period, recovering to CLAIMED", issue_num)
                if not dry_run:
                    store.update_fields(
                        issue_num,
                        status="CLAIMED",
                        warned_at=None,
                        takeover_at=None,
                        lease_until=now + cfg.lease_duration_sec,
                    )
                    set_issue_status_label(cfg.repo_root, issue_num, "status:claimed")
                    post_fsm_comment(
                        cfg.repo_root,
                        issue_num,
                        "✅ **宽限期内检测到新活动，租约已恢复（`Claimed`）**。",
                        {"event": "lease_recovered", "epoch": t["epoch"]},
                    )
                continue

            # 超过 takeover_at (30min) 仍无进展 -> 强杀旧进程组，递增 epoch 新会话接管
            if t["takeover_at"] and now > t["takeover_at"]:
                new_epoch = t["epoch"] + 1
                log.warning("Issue #%d grace expired, killing pgid=%s and taking over with epoch=%d", issue_num, t["worker_pgid"], new_epoch)
                if dry_run:
                    continue
                if budget is not None and budget.remaining <= 0:
                    log.info(
                        "No global worker slots available; deferring takeover for issue #%d",
                        issue_num,
                    )
                    continue

                kill_worker_pgid(t["worker_pgid"])
                new_wt = (cfg.worktree_root / f"issue-{issue_num}-e{new_epoch}").resolve()
                slot = prepare_fresh_worktree(cfg, store, issue_num, new_wt, t["branch_name"])

                labels = [lb["name"] for lb in detail.get("labels", [])]
                store.update_fields(
                    issue_num,
                    status="CLAIMED",
                    epoch=new_epoch,
                    worker_pgid=None,
                    session_id=None,
                    worktree_path=str(new_wt),
                    allow_flags=json.dumps(extract_allow_flags(labels)),
                    claimed_at=now,
                    warned_at=None,
                    takeover_at=None,
                    lease_until=now + cfg.lease_duration_sec,
                )
                set_issue_status_label(cfg.repo_root, issue_num, "status:claimed", labels)
                post_fsm_comment(
                    cfg.repo_root,
                    issue_num,
                    f"⚡ **宽限期超时未响应，已终止旧会话并启动新会话接管（`epoch={new_epoch}`）**。",
                    {"event": "takeover", "epoch": new_epoch},
                )
                spawn_worker(cfg, store, issue_num, new_epoch, action="fix", slot=slot)
                if budget is not None:
                    budget.consume()


# ---------------------------------------------------------------------------
# 3. NeedsDecision 巡检：人工拍板移除标签后热恢复会话
# ---------------------------------------------------------------------------
def scan_needs_decision(
    cfg: Config, store: TaskStore, dry_run: bool = False, budget: "WorkerBudget | None" = None
) -> None:
    now = int(time.time())
    for t in store.list_by_statuses(("NEEDS_DECISION",)):
        issue_num = t["issue_number"]
        wt_path = Path(t["worktree_path"])
        detail = get_issue_detail(cfg.repo_root, issue_num)
        labels = [lb["name"] for lb in detail.get("labels", [])]

        if detail.get("state") == "CLOSED":
            if not dry_run:
                cleanup_worktree(cfg.repo_root, wt_path)
                store.update_fields(issue_num, status="CLOSED", worker_pgid=None)
                store.set_phase(issue_num, "done", "issue closed")
            continue
        if detail.get("state") != "OPEN":
            log.warning(
                "Issue #%d detail unavailable (state=%s); skipping decision check this tick",
                issue_num,
                detail.get("state"),
            )
            continue
        if has_human_assignee(detail, cfg.bot_github_login):
            continue

        if "status:needs-decision" in labels:
            continue
        if "mode:plan" in labels:
            # 计划模式下必须等人工同时移除 mode:plan 与 status:needs-decision。
            log.info("Issue #%d still has mode:plan; waiting for plan approval", issue_num)
            continue

        # 人工已移除 status:needs-decision 标签
        pr_num = t["pr_number"]
        if pr_num:
            try:
                pr_info = inspect_pr_status(
                    cfg.repo_root,
                    int(pr_num),
                    cfg.review_bots,
                    trusted_users=cfg.trusted_users,
                )
            except Exception as exc:
                log.warning(
                    "PR #%d status unavailable for decision-approved issue #%d: %s; "
                    "keeping NEEDS_DECISION for retry",
                    int(pr_num),
                    issue_num,
                    exc,
                )
                continue
            head_sha = pr_info.get("head_sha") or ""
            if (
                head_sha
                and pr_info.get("state") == "OPEN"
                and not pr_info.get("checks_pending")
                and not pr_info.get("failed_checks")
                and not pr_info.get("actionable_feedback")
            ):
                if dry_run:
                    log.info(
                        "[DryRun] Would return decision-approved issue #%d to PR_OPENED "
                        "for green PR #%d (SHA %s) without waking AI",
                        issue_num,
                        int(pr_num),
                        head_sha[:8],
                    )
                    continue
                allow_flags = extract_allow_flags(labels)
                store.update_fields(
                    issue_num,
                    status="PR_OPENED",
                    allow_flags=json.dumps(allow_flags),
                    needs_decision_at=None,
                    worker_pgid=None,
                    fix_rounds=0,
                    # 让同 tick 后面的 scan_open_prs 重新评估该 head 并通知人工。
                    last_handled_sha=None,
                )
                store.set_phase(issue_num, "waiting_ci", f"PR #{pr_num} green")
                set_issue_status_label(cfg.repo_root, issue_num, "status:pr-opened", labels)
                post_fsm_comment(
                    cfg.repo_root,
                    issue_num,
                    f"✅ **检测到人工拍板完成（豁免项：`{allow_flags or '无'}`），"
                    f"PR #{pr_num}（`{head_sha[:8]}`）最新提交 CI 已全绿，"
                    "直接恢复 PR 监控并通知人工 Review/Merge，不再唤醒 AI 会话**。",
                    {
                        "event": "decision_resumed_green",
                        "epoch": t["epoch"],
                        "allow": allow_flags,
                        "pr": int(pr_num),
                        "sha": head_sha,
                    },
                )
                log.info(
                    "Decision-approved issue #%d has green PR #%d (SHA %s); "
                    "returned to PR_OPENED without waking AI",
                    issue_num,
                    int(pr_num),
                    head_sha[:8],
                )
                continue

        if dry_run:
            log.info("[DryRun] Would resume decision-approved issue #%d", issue_num)
            continue

        if wt_path.exists():
            if cfg.max_daily_cost_usd > 0:
                spent = store.sum_daily_cost(now - 86400)
                if spent >= cfg.max_daily_cost_usd:
                    log.warning(
                        "Daily cost budget reached ($%.2f/$%.2f); skip decision resume for issue #%d",
                        spent,
                        cfg.max_daily_cost_usd,
                        issue_num,
                    )
                    break
            available = cfg.max_concurrent_workers - store.count_running_workers()
            if budget is not None:
                available = min(available, budget.remaining)
            if available <= 0:
                log.info(
                    "No worker slots available; deferring decision resume for issue #%d",
                    issue_num,
                )
                break
            allow_flags = extract_allow_flags(labels)
            store.update_fields(
                issue_num,
                status="CLAIMED",
                allow_flags=json.dumps(allow_flags),
                needs_decision_at=None,
                claimed_at=now,
                lease_until=now + cfg.lease_duration_sec,
                fix_rounds=0,  # 人工拍板后重置 PR 修复熔断计数
            )
            store.set_phase(issue_num, "preparing", "resuming decision")
            set_issue_status_label(cfg.repo_root, issue_num, "status:claimed", labels)
            post_fsm_comment(
                cfg.repo_root,
                issue_num,
                f"▶️ **检测到人工拍板完成（豁免项：`{allow_flags or '无'}`），正在唤醒原挂起会话继续执行**。",
                {"event": "decision_resumed", "epoch": t["epoch"], "allow": allow_flags},
            )
            spawn_worker(cfg, store, issue_num, t["epoch"], action="resume_decision")
            if budget is not None:
                budget.consume()
        else:
            # 若本地 Worktree 已被人工清理，则回退至待认领池
            store.update_fields(issue_num, status="RELEASED", worker_pgid=None)
            store.set_phase(issue_num, "", "worktree missing")
            set_issue_status_label(cfg.repo_root, issue_num, "status:claim-ready", labels)


# ---------------------------------------------------------------------------
# 4. PROpened 巡检：CI + CodeRabbit 聚合防抖唤醒、3 轮熔断与 Closed 回收
# ---------------------------------------------------------------------------
def scan_open_prs(
    cfg: Config, store: TaskStore, dry_run: bool = False, budget: "WorkerBudget | None" = None
) -> None:
    now = int(time.time())
    for t in store.list_by_statuses(("PR_OPENED",)):
        issue_num = t["issue_number"]
        pr_num = t["pr_number"]
        wt_path = Path(t["worktree_path"])
        detail = get_issue_detail(cfg.repo_root, issue_num)
        if detail.get("missing"):
            log.warning(
                "Issue #%d no longer exists on GitHub; closing stale PR_OPENED task",
                issue_num,
            )
            if not dry_run:
                kill_worker_pgid(t["worker_pgid"])
                cleanup_worktree(cfg.repo_root, wt_path)
                store.update_fields(issue_num, status="CLOSED", worker_pgid=None)
                store.set_phase(issue_num, "done", "issue missing")
            continue
        if detail.get("state") not in ("OPEN", "CLOSED"):
            log.warning(
                "Issue #%d detail unavailable (state=%s); skipping PR check this tick",
                issue_num,
                detail.get("state"),
            )
            continue
        worker_pgid = t["worker_pgid"]
        if is_pgid_alive(worker_pgid) or not pr_num:
            pause_for_human_takeover(cfg, store, t, detail, dry_run)
            continue

        if worker_pgid is not None:
            if pause_for_human_takeover(cfg, store, t, detail, dry_run):
                continue
            log.warning(
                "Worker process pgid=%s for issue #%d (PR #%d) died unexpectedly; escalating",
                worker_pgid,
                issue_num,
                pr_num,
            )
            if not dry_run:
                store.update_fields(
                    issue_num,
                    status="NEEDS_DECISION",
                    worker_pgid=None,
                    needs_decision_at=now,
                )
                store.set_phase(issue_num, "needs_decision", f"worker crashed (pgid={worker_pgid})")
                set_issue_status_label(cfg.repo_root, issue_num, "status:needs-decision")
                post_fsm_comment(
                    cfg.repo_root,
                    issue_num,
                    f"⚠️ **PR #{pr_num} 的自动修复会话进程（pgid `{worker_pgid}`）已意外终止**，"
                    "Worktree 现场已保留；已转 `NeedsDecision` 防止任务永久卡死。\n\n"
                    "👉 请排查进程被终止原因（OOM / 被 kill 等），完成后移除 `status:needs-decision` 标签继续。"
                    + format_maintainer_cc(cfg.maintainers, cfg.bot_github_login),
                    {"event": "resume_pr_crashed", "pr": pr_num, "pgid": worker_pgid},
                )
            continue

        pr_info = inspect_pr_status(
            cfg.repo_root,
            pr_num,
            cfg.review_bots,
            trusted_users=cfg.trusted_users,
        )

        # PR 已合并或关闭 -> 回收 Worktree 并标记 Closed
        if pr_info["state"] in ("MERGED", "CLOSED"):
            log.info("PR #%d is %s, cleaning up worktree for issue #%d", pr_num, pr_info["state"], issue_num)
            if not dry_run:
                cleanup_worktree(cfg.repo_root, wt_path)
                store.update_fields(issue_num, status="CLOSED", worker_pgid=None)
                store.set_phase(issue_num, "done", f"PR #{pr_num} {pr_info['state'].lower()}")
                set_issue_status_label(cfg.repo_root, issue_num, None)
            continue

        if pause_for_human_takeover(cfg, store, t, detail, dry_run):
            continue
        head_sha = pr_info["head_sha"]
        if head_sha == t["last_handled_sha"]:
            continue

        # Debounce until checks finish and configured review bots see the current SHA.
        if pr_info["checks_pending"]:
            continue
        elapsed_since_push = now - pr_info["pushed_ts"]
        if not pr_info["review_bots_seen_head"] and elapsed_since_push < cfg.pr_debounce_sec:
            continue

        failed_checks = pr_info["failed_checks"]
        feedback_items = pr_info["actionable_feedback"]

        # Case A: CI 全绿且无未解决评审意见 -> 通知人工 Review & Merge（绝不自动 Merge）
        if not failed_checks and not feedback_items:
            log.info("PR #%d (SHA %s) is all green! Ready for human review.", pr_num, head_sha[:8])
            if not dry_run:
                store.update_fields(issue_num, last_handled_sha=head_sha, green_notified_sha=head_sha)
                store.set_phase(issue_num, "waiting_ci", f"PR #{pr_num} green")
                if cfg.mark_pr_ready_on_green and pr_info["is_draft"]:
                    run_gh(["pr", "ready", str(pr_num)], cwd=cfg.repo_root, check=False)
                if t["green_notified_sha"] != head_sha:
                    if cfg.maintainers:
                        request_pr_reviewers(
                            cfg.repo_root, pr_num, cfg.maintainers, cfg.bot_github_login
                        )
                    post_fsm_comment(
                        cfg.repo_root,
                        issue_num,
                        f"✅ **PR #{pr_num}（`{head_sha[:8]}`）CI 全绿且无待修复评审意见**，请人工 Review 并 Merge（系统严格禁止自动合入）。"
                        + format_maintainer_cc(cfg.maintainers, cfg.bot_github_login),
                        {"event": "ready_for_human_merge", "pr": pr_num, "sha": head_sha},
                    )
            continue

        # Case B: 存在红灯或评审意见 -> 检查熔断上限（默认最多自动唤醒 3 轮）
        next_round = t["fix_rounds"] + 1
        if next_round > cfg.max_pr_fix_rounds:
            log.warning("PR #%d exceeded max fix rounds (%d), escalating to NEEDS_DECISION", pr_num, cfg.max_pr_fix_rounds)
            if not dry_run:
                store.update_fields(
                    issue_num,
                    status="NEEDS_DECISION",
                    last_handled_sha=head_sha,
                    needs_decision_at=now,
                )
                store.set_phase(issue_num, "needs_decision", f"PR #{pr_num} max fix rounds reached")
                set_issue_status_label(cfg.repo_root, issue_num, "status:needs-decision")
                post_fsm_comment(
                    cfg.repo_root,
                    issue_num,
                    f"🛑 **PR #{pr_num} 连续 {cfg.max_pr_fix_rounds} 轮自动修复仍未全绿，触发熔断转 `NeedsDecision`**，请人工介入指导。"
                    + format_maintainer_cc(cfg.maintainers, cfg.bot_github_login),
                    {"event": "pr_fix_circuit_break", "pr": pr_num, "rounds": t["fix_rounds"]},
                )
            continue

        if dry_run:
            log.info("[DryRun] Would wake session for PR #%d round %d", pr_num, next_round)
            continue

        if cfg.max_daily_cost_usd > 0:
            spent = store.sum_daily_cost(now - 86400)
            if spent >= cfg.max_daily_cost_usd:
                log.warning(
                    "Daily cost budget reached ($%.2f/$%.2f); skip PR #%d fix wakeup",
                    spent,
                    cfg.max_daily_cost_usd,
                    pr_num,
                )
                break

        available = cfg.max_concurrent_workers - store.count_running_workers()
        if budget is not None:
            available = min(available, budget.remaining)
        if available <= 0:
            log.info(
                "No worker slots available; deferring PR #%d fix round",
                pr_num,
            )
            break

        if not wt_path.exists():
            log.warning(
                "Worktree missing for PR #%d (issue #%d); escalating without deleting anything",
                pr_num,
                issue_num,
            )
            store.update_fields(
                issue_num,
                status="NEEDS_DECISION",
                last_handled_sha=head_sha,
                needs_decision_at=now,
            )
            store.set_phase(issue_num, "needs_decision", f"PR #{pr_num} worktree missing")
            set_issue_status_label(cfg.repo_root, issue_num, "status:needs-decision")
            post_fsm_comment(
                cfg.repo_root,
                issue_num,
                f"⚠️ **PR #{pr_num} 需要第 {next_round} 轮修复，但本地 Worktree 已丢失**。"
                "已转 `NeedsDecision` 保留 PR 现状；请人工检查或移除 `status:needs-decision` 重建 Worktree。"
                + format_maintainer_cc(cfg.maintainers, cfg.bot_github_login),
                {"event": "worktree_missing", "pr": pr_num},
            )
            continue

        # 聚合 CI 报错日志与 CodeRabbit 评审详情写入 Worktree，唤醒原会话复用 Cache 修复
        skip_key = (issue_num, head_sha)
        if failed_checks:
            fetched_logs = fetch_failed_check_logs(cfg.repo_root, failed_checks)
            if not fetched_logs.ok:
                consecutive = _log_fetch_skip_streaks.get(skip_key, 0) + 1
                _log_fetch_skip_streaks[skip_key] = consecutive
                log.warning(
                    "PR #%d (SHA %s) CI failure logs unavailable "
                    "(consecutive skipped ticks=%d): %s; skipping this fix round "
                    "(no feedback file, no fix round consumed, no comment)",
                    pr_num,
                    head_sha[:8],
                    consecutive,
                    "; ".join(fetched_logs.errors) or "unknown error",
                )
                continue
            _log_fetch_skip_streaks.pop(skip_key, None)
            ci_log_md = fetched_logs.markdown
        else:
            _log_fetch_skip_streaks.pop(skip_key, None)
            ci_log_md = "无 CI 失败项。"
        review_md = "\n\n".join(feedback_items) if feedback_items else "无未解决的评审意见。"
        aggregated_md = (
            f"# PR #{pr_num} Feedback (Commit `{head_sha}` - Fix Round {next_round})\n\n"
            f"## 1. GitHub CI 失败日志\n{ci_log_md}\n\n"
            f"## 2. AI Review / Reviewer 未解决意见\n{review_md}\n"
        )
        (wt_path / ".claimd-feedback.md").write_text(aggregated_md, encoding="utf-8")

        store.update_fields(
            issue_num,
            fix_rounds=next_round,
            last_handled_sha=head_sha,
            lease_until=now + cfg.lease_duration_sec,
        )
        store.set_phase(issue_num, "fixing_pr", f"round {next_round}/{cfg.max_pr_fix_rounds}")
        reasons: list[str] = []
        if failed_checks:
            names = "、".join(f"`{c.get('name', 'check')}`" for c in failed_checks)
            reasons.append(f"CI 失败：{names}")
        if feedback_items:
            reasons.append(f"未解决评审意见 {len(feedback_items)} 条")
        reason_text = "；".join(reasons) or "新的失败状态"
        post_fsm_comment(
            cfg.repo_root,
            issue_num,
            f"🔧 **PR #{pr_num} 触发第 {next_round}/{cfg.max_pr_fix_rounds} 轮自动修复**：{reason_text}。"
            "已将失败日志与未解决评审意见汇总至 `.claimd-feedback.md` 并唤醒原会话。",
            {
                "event": "pr_fix_started",
                "pr": pr_num,
                "sha": head_sha,
                "round": next_round,
            },
        )
        spawn_worker(cfg, store, issue_num, t["epoch"], action="resume_pr")
        if budget is not None:
            budget.consume()


# ---------------------------------------------------------------------------
# 5. 只读 PR 预审（Native PR Triage / Pre-Review）
# ---------------------------------------------------------------------------
def scan_pr_triage(
    cfg: Config,
    store: TaskStore,
    dry_run: bool = False,
    budget: "WorkerBudget | None" = None,
) -> None:
    """在人类终审前做独立只读预审；默认关闭，审查会话绝不复用开发会话。"""
    if not cfg.triage_enabled:
        return
    if budget is not None and budget.paused:
        log.info("Worker budget paused; skip PR triage this tick")
        return
    if cfg.max_daily_cost_usd > 0:
        spent = store.sum_daily_cost(int(time.time()) - 86400)
        if spent >= cfg.max_daily_cost_usd:
            log.warning(
                "Daily cost budget reached ($%.2f/$%.2f); skip PR triage",
                spent,
                cfg.max_daily_cost_usd,
            )
            return

    for pr in list_open_prs(cfg.repo_root):
        pr_number = int(pr.get("number") or 0)
        head_sha = str(pr.get("head_sha") or "")
        if not pr_number:
            continue
        if pr.get("draft"):
            continue
        labels = [str(lb) for lb in pr.get("labels") or []]
        if "triage:skip" in labels:
            continue
        internal = is_internal_pr(cfg, pr)
        if cfg.triage_scope == "internal" and not internal:
            continue
        if cfg.triage_scope == "external" and internal:
            continue
        prior = store.get_pr_triage(pr_number)
        if prior and prior.get("last_triaged_sha") == head_sha:
            continue
        if cfg.triage_require_ci_green:
            status = inspect_pr_status(
                cfg.repo_root, pr_number, cfg.review_bots, cfg.trusted_users
            )
            if status.get("checks_pending") or status.get("failed_checks"):
                continue
        if dry_run:
            log.info(
                "[DryRun] Would triage PR #%d (%s) sha=%s",
                pr_number,
                pr.get("title"),
                head_sha[:8],
            )
            continue
        if cfg.max_daily_cost_usd > 0:
            spent = store.sum_daily_cost(int(time.time()) - 86400)
            if spent >= cfg.max_daily_cost_usd:
                log.warning(
                    "Daily cost budget reached mid-tick ($%.2f/$%.2f); stop PR triage",
                    spent,
                    cfg.max_daily_cost_usd,
                )
                break
        try:
            result = run_pr_triage(cfg, store, pr)
        except Exception as exc:  # 单个 PR 失败不阻断整轮 tick
            log.warning("PR #%d triage failed: %s", pr_number, exc)
            continue
        log.info(
            "PR #%d triaged: %s (cost=$%.4f, turns=%d)",
            pr_number,
            result.get("verdict"),
            float(result.get("cost_usd") or 0.0),
            int(result.get("num_turns") or 0),
        )


# ---------------------------------------------------------------------------
# 5. Open 待办池扫描与原子认领
# ---------------------------------------------------------------------------
def scan_claimable_issues(
    cfg: Config, store: TaskStore, dry_run: bool = False, budget: "WorkerBudget | None" = None
) -> None:
    running = store.count_running_workers()
    available_slots = cfg.max_concurrent_workers - running
    if budget is not None:
        available_slots = min(available_slots, budget.remaining)
    if available_slots <= 0:
        return

    if cfg.max_daily_cost_usd > 0:
        spent = store.sum_daily_cost(int(time.time()) - 24 * 3600)
        if spent >= cfg.max_daily_cost_usd:
            log.warning(
                "Daily cost $%.2f reached budget $%.2f; skipping new claims",
                spent,
                cfg.max_daily_cost_usd,
            )
            return

    candidates = list_claim_ready_issues(cfg.repo_root)
    for item in candidates:
        if available_slots <= 0:
            break
        issue_num = int(item["number"])
        if has_human_assignee(item, cfg.bot_github_login):
            continue
        existing = store.get_task(issue_num)
        if existing and existing["status"] in ("CLAIMED", "WARNED", "PR_OPENED", "NEEDS_DECISION"):
            continue

        labels = [lb["name"] for lb in item.get("labels", [])]
        allow_flags = extract_allow_flags(labels)
        worker_action = "plan" if "mode:plan" in labels else "fix"

        if dry_run:
            log.info(
                "[DryRun] Would claim issue #%d (%s, action=%s)",
                issue_num,
                item.get("title"),
                worker_action,
            )
            available_slots -= 1
            continue

        claimed = store.try_claim_issue(
            issue_num,
            cfg.worktree_root,
            allow_flags,
            cfg.lease_duration_sec,
            cfg.branch_prefix,
        )
        if not claimed:
            continue

        wt_path = Path(claimed["worktree_path"])
        try:
            slot = prepare_fresh_worktree(cfg, store, issue_num, wt_path, claimed["branch_name"])
        except Exception as exc:
            # Worktree 创建失败（如 git fetch 瞬断）不能把任务空悬到租约超时。
            log.warning("Failed to prepare worktree for issue #%d: %s", issue_num, exc)
            store.update_fields(issue_num, status="RELEASED", worker_pgid=None)
            store.set_phase(issue_num, "", "worktree prepare failed")
            post_fsm_comment(
                cfg.repo_root,
                issue_num,
                f"⚠️ **Worktree 创建失败，任务已退回待认领池**：{exc}",
                {"event": "released", "epoch": claimed["epoch"], "reason": "worktree_prepare_failed"},
            )
            continue
        set_issue_status_label(cfg.repo_root, issue_num, "status:claimed", labels)
        if cfg.auto_assign_bot and cfg.bot_github_login.strip():
            assign_issue(cfg.repo_root, issue_num, cfg.bot_github_login)
        post_fsm_comment(
            cfg.repo_root,
            issue_num,
            f"🤖 **L0 已认领该任务（`epoch={claimed['epoch']}`）**，分配独立 Worktree 并启动 90 分钟软租约。",
            {
                "event": "claimed",
                "epoch": claimed["epoch"],
                "lease_until": claimed["lease_until"],
            },
        )
        spawn_worker(cfg, store, issue_num, claimed["epoch"], action=worker_action, slot=slot)
        if budget is not None:
            budget.consume()
        available_slots -= 1


_last_housekeeping_ts: dict[str, float] = {}


def run_tick(
    cfg: Config,
    store: TaskStore,
    dry_run: bool = False,
    budget: "WorkerBudget | None" = None,
) -> None:
    scan_main_ci_failures(cfg, store, dry_run=dry_run)
    scan_active_leases(cfg, store, dry_run=dry_run, budget=budget)
    scan_needs_decision(cfg, store, dry_run=dry_run, budget=budget)
    scan_open_prs(cfg, store, dry_run=dry_run, budget=budget)
    scan_pr_triage(cfg, store, dry_run=dry_run, budget=budget)
    scan_claimable_issues(cfg, store, dry_run=dry_run, budget=budget)

    now = time.time()
    key = str(cfg.repo_root)
    if now - _last_housekeeping_ts.get(key, 0.0) >= 3600:
        scan_housekeeping(cfg, dry_run=dry_run)
        _last_housekeeping_ts[key] = now


def main() -> None:
    parser = argparse.ArgumentParser(description="L0 Autonomous Issue-to-PR Orchestrator")
    parser.add_argument("--once", action="store_true", help="仅执行单次巡检后退出")
    parser.add_argument("--dry-run", action="store_true", help="只打印拟执行动作，不写库不改 GitHub")
    parser.add_argument("--init-labels", action="store_true", help="初始化仓库所需的 GitHub Labels")
    args = parser.parse_args()

    cfg = load_config()
    cfg.ensure_dirs()
    configure_logging(cfg)
    store = TaskStore(cfg.db_path)

    try:
        if args.init_labels:
            ensure_labels(cfg.repo_root)
            log.info("GitHub labels initialized.")
            if args.once and not args.dry_run:
                return

        if args.once:
            run_tick(cfg, store, dry_run=args.dry_run)
            return

        log.info("L0 Daemon started (repo=%s, poll=%ds, max_workers=%d)", cfg.repo_root, cfg.poll_interval_sec, cfg.max_concurrent_workers)
        while True:
            try:
                run_tick(cfg, store, dry_run=args.dry_run)
            except Exception as exc:
                log.exception("Tick error (will retry next cycle): %s", exc)
            time.sleep(cfg.poll_interval_sec)
    finally:
        store.close()
        close_managed_log_handlers()


if __name__ == "__main__":
    main()
