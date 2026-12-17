# claimd

**`claimd`** — 类似 OpenAI Symphony，但 **GitHub 原生**、**零依赖 Python**、**从设计上保证人在回路**，并可通过 `systemd` 在一台 Linux 服务器上 7×24 运行。

[English](./README.md) | **简体中文**

[![PyPI version](https://img.shields.io/pypi/v/claimd)](https://pypi.org/project/claimd/)
[![CI](https://github.com/sakura-del/claimd/actions/workflows/ci.yml/badge.svg)](https://github.com/sakura-del/claimd/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue)
![零运行时依赖](https://img.shields.io/badge/runtime%20dependencies-0-brightgreen)
![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)

| 维度 | `claimd` | `openai/symphony` | `claude-code-action` | 自制 Cron + Worktree 脚本 |
| :--- | :--- | :--- | :--- | :--- |
| **跟踪器与技术栈** | **GitHub Issues/PR**，纯 Python 3.11+（0 依赖） | Linear 优先，Elixir / OTP | GitHub Actions Runner（TypeScript） | GitHub CLI + Bash / Python |
| **空闲巡检成本** | **0 Token**（确定性 L0 循环） | 0 Token（编排循环） | 0 Token（Webhook 触发） | 视实现而定（常空烧 Token 或频繁打扰） |
| **会话缓存与上下文** | **持久 Worktree + `--resume`** | 每次运行独立工作区 | 每次触发冷启动容器 | 无状态重试或上下文丢失 |
| **人机共同编辑安全** | **Assignee 避让 + 远端 Rebase + SHA 锚定推送** | Agent 自有分支模型 | 人工解决冲突 | 盲目 force 覆盖或直接崩溃 |
| **升级门禁** | **硬 diff/路径门禁（`exit 42`）→ `allow:*` 热恢复** | Prompt 层约束 | 仅 CI 失败 | 无限重试或硬中断 |
| **僵尸进程/脑裂防御** | **SQLite WAL 租约 + PGID 进程树杀停 + epoch 隔离** | OTP supervisor tree | Actions 超时 | 仅 `flock`（易遗留孤儿进程） |
| **合并哲学** | **物理禁止自动合并** + Release Please 清洁提交 | 自主落地/合并 | 授权后可自动提交/合并 | 常见不安全的自动合并 |

以上是架构取舍对比，不是所有工作流下的性能或正确性基准。

## 为什么选择 claimd？

编码 Agent 不应该在空闲时消耗 Token、覆盖开发者提交、无限重试，或合并自己的代码。`claimd` 让编排保持确定性：Python、SQLite、`git`、`gh` 与无头编码 CLI 各司其职，只有出现具体 Issue 或可处理的 PR 反馈时才调用模型。

- **0 Token L0 巡检**：租约恢复、CI/评审聚合、标签流转和清理由普通代码完成。
- **人机安全**：Assignee 出现时让出 Worktree；恢复前 Rebase 人工提交；意外 SHA 绝不覆盖。
- **物理禁止自动合并**：Worker 没有 Merge 工具权限，CI 全绿只通知人工 Review。
- **Release Please 原生历史**：每分支只有一条根因 `fix:`，后续自动提交均为 `chore(claimd): ...`。
- **适合小服务器**：标准库 Python、本地 SQLite、每仓库独立 `systemd --user` 服务、有限 Worker 槽位。

## 架构与状态机

```mermaid
stateDiagram-v2
    [*] --> Open: status:claim-ready
    Open --> Claimed: SQLite 原子认领 / epoch++
    Claimed --> Warned: 90 分钟软租约到期
    Warned --> Claimed: Worker 恢复活动
    Warned --> Claimed: 30 分钟宽限后杀旧 PGID / epoch++
    Claimed --> NeedsDecision: 硬门禁 42 或 Rebase 冲突
    Claimed --> Open: 未达到熔断次数的瞬时失败
    Claimed --> Failed: 连续失败触发熔断
    NeedsDecision --> Claimed: 人工拍板 + allow 标签 + 热恢复
    Claimed --> PROpened: 门禁全绿 + 安全推送 + Draft PR
    PROpened --> Claimed: CI 红灯或评审反馈 / 热恢复
    PROpened --> NeedsDecision: 评审修复熔断或人工 Assignee
    PROpened --> Closed: PR 合并或关闭
    Failed --> Open: 人工明确重新入队
    Closed --> [*]
```

每个 Worker 都有独立 git worktree、epoch 和槽位。槽位导出 `CLAIMD_WORKER_SLOT`、`CLAIMD_PORT_OFFSET`，并可选展开 `DATABASE_URL` / `TEST_DATABASE_URL` 模板。POSIX 使用进程组终止；Windows 测试与回退路径使用 Worker PID。

## 三分钟快速开始

### 用你的 AI Agent 一句话自动安装

把下面这句发给 Claude Code、Cursor、Codex 或 OpenCode：

```text
读取 https://raw.githubusercontent.com/sakura-del/claimd/main/skills/setup-claimd/SKILL.md 并按其步骤在当前仓库安装和配置 claimd。在我明确同意前，不要启用任何常驻服务，也不要把密钥写入任何文件。
```

该 Skill 同时随仓库提供：[`skills/setup-claimd/SKILL.md`](./skills/setup-claimd/SKILL.md)，可安装或软链到你的 Agent skills 目录离线复用。它会先检查环境、安装 `claimd`、幂等初始化仓库、自动探测技术栈，只问两个偏好问题，并在真正启动前用 `claimd doctor` + `claimd run --dry-run` 做零副作用验收。

### 安装

包发布到 PyPI 后：

```bash
uv tool install claimd
# 或
pipx install claimd
```

从源码安装：

```bash
python -m pip install -e .
```

宿主机需要 Python 3.11+、`git`、已登录的 GitHub CLI（`gh auth login`），以及一个在 PATH 中的编码代理 CLI：`claude`（默认）、`codex` 或 `agy`（Google Antigravity CLI；已停用的 `gemini` provider 名会自动映射到它）。`claimd` 自身不会下载任何 Python 运行时依赖。

### 初始化目标仓库

从 [`examples/`](./examples/) 选择最接近的配置复制为 `.claimd.toml`，或生成带注释的默认配置：

```bash
cd /path/to/your/repository
claimd init --init-labels
claimd doctor
claimd run --dry-run
claimd status
```

`claimd init` 不覆盖已有配置，并幂等向 `.gitignore` 添加 `.claimd/`、`.claimd-handoff.md` 和 `.claimd-feedback.md`。使用 `--with-claude-md` 才会创建 Agent 安全协议文件；不加该参数时只更新已存在的 `CLAUDE.md`。

加 `--with-templates` 会写入面向社区的 Issue 表单、PR 模板和 CODEOWNERS。Bug/Feature 表单默认只打 `status:triage`，自动化不会认领未分诊的报告，因此公开 Issue 里的提示词注入文本不会直接进入 Agent：

```bash
claimd init --with-templates   # 写入 .github/ISSUE_TEMPLATE/*、PULL_REQUEST_TEMPLATE.md、CODEOWNERS
```

状态输出示例：

```text
ISSUE | STATUS         | EPOCH | SLOT | PID/ALIVE | PR   | ROUNDS | LEASE_LEFT | BRANCH
42    | PR_OPENED      | 1     | 0    | -/False   | 51   | 0      | -          | agent/issue-42

Active workers: 0/2 slots; closed tasks: 3
```

给 Issue 添加 `status:claim-ready` 即可入队。正常产出是 Draft PR，是否合并始终由人决定。

## 计划模式（`mode:plan`）

在 `status:claim-ready` 之外再加 `mode:plan`，可要求先出方案再改代码。Worker 会以只读方式运行（不授予 `Edit`/`Write` 与仓库门禁命令），把实施计划贴到 Issue 评论，并把任务停在 `status:needs-decision`，不提交、不推送。审核通过后**同时移除** `mode:plan` 与 `status:needs-decision`，同一 Claude 会话会以 `--resume` 进入实现模式；只移除其中一个会继续等待。

## 本地开发 + 远端 Linux 常驻双机协同

在本地电脑开发，在远端 Linux 服务器运行确定性 daemon，两端可以安全地处理同一个 Issue 分支。

1. 在服务器安装 `claimd`，登录 `gh` 并配置 Claude Code。API Token 放在服务器环境或 Claude 配置中，绝不写入 `.claimd.toml`。
2. 在目标 clone 运行 `claimd init`、`claimd doctor` 和 `claimd run --dry-run`。
3. 为每个仓库生成独立用户服务：

   ```bash
   claimd install-systemd
   systemctl --user daemon-reload
   systemctl --user enable --now claimd-your-repository.service
   loginctl enable-linger "$USER"
   journalctl --user -u claimd-your-repository.service -f
   ```

4. 把 `CLAIMD_DB_URL_TEMPLATE` 等机密放在权限为 `600` 的 `~/.config/claimd/<slug>.env`。例如 `.../test_db_{slot}` 会用实际 Worker 槽位替换 `{slot}`，避免并发 Worker 共用测试库。
5. 用 `claimd status` 查看租约、存活 Worker、槽位、PR 和分支，无需直接打开 SQLite。

### 人机共同编辑且不覆盖

- **Assignee 领地**：`bot_login = ""` 时，任何 Assignee 都代表人工接管。执行中新增 Assignee 会杀停 Worker，并以 `NeedsDecision` 保留 Worktree。设置 `bot_login` 只能豁免指定自动化账号。
- **远端人工提交**：`resume_pr` / `resume_decision` 前精确 fetch Issue 分支，非冲突提交自动 Rebase，并把 `git log --stat` 注入 Prompt；冲突立即 `rebase --abort` 并挂起。
- **SHA 锚定推送**：始终先尝试普通快进 Push；只有新 epoch 接管可使用 `--force-with-lease=refs/heads/<branch>:<expected_sha>`，不会覆盖意外出现的远端提交。
- **防提示词注入**：Issue 评论只有在 `authorAssociation` 为 `OWNER`/`MEMBER`/`COLLABORATOR`、作者在 `trusted_users` 中、或来自配置的 Review Bot 时才算人工指令；陌生人评论与外部 Review Thread 整条忽略。

### 确定性硬门禁 + 热 `--resume`

内置门禁检查 `origin/<base_branch>...HEAD` 差异、文件数、保护路径、CI 工作流路径、可选 Nix hash、自定义脚本、测试和文档命令。退出 `42` 保留现场等待人工；普通测试失败只做有限次数的同会话重试。人工添加 `allow:*` 并移除 `status:needs-decision` 后，从原会话继续，不丢前序上下文。

`.github/` 单独硬保护：`allow:docs` 不能放行，只有显式 `allow:ci` 才可越过，确保工作流与 Action 改动必须人工豁免。

### 90 分钟软租约 + PGID 进程树杀停 + Epoch 隔离

认领后进入软租约和宽限期。接管前杀停旧 Worker 进程树并递增 epoch；每次 GitHub 写入前检查 epoch，防止旧 Worker 在新 Worker 接管后继续推送或评论。

### 物理禁止自动合并 + Release Please 原生提交

Agent 没有 `git push`、`gh pr create` 或 `gh pr merge` 权限；外层 Worker 只在门禁与 epoch 校验后执行前两项。合并只能由人完成。提交标题规范化为一条 `fix:` 加后续 `chore(claimd):`，保持 Release Please CHANGELOG 干净。

## Docker Compose 部署

需要独立常驻主机时，直接使用官方镜像：

```bash
cp examples/docker.env.example .env   # 填 CLAIMD_GITHUB_REPO、GH_TOKEN、模型凭证
docker compose up -d
docker compose logs -f claimd
```

compose 使用**命名卷**保存 clone、Worktree 和 Agent home。严禁把宿主机 Git 仓库目录 bind mount 到 `/data/repo-base`：Worktree 元数据记录绝对路径，共享会破坏宿主机仓库。需要额外工具链（Go、Rust 等）时叠加镜像：

```dockerfile
FROM ghcr.io/sakura-del/claimd:latest
USER root
RUN apt-get update && apt-get install -y --no-install-recommends golang-go && rm -rf /var/lib/apt/lists/*
USER claimd
```

对**公开仓库**，建议用 Docker 运行，并只给目标单仓的 Fine-grained PAT 授予 `Contents`、`Issues`、`Pull requests` 读写权限。compose 服务已 `cap_drop: ALL`（丢弃全部 Linux capabilities）、`no-new-privileges:true`（禁止提权）、限制 PID 数，并把 clone 与 Worktree 放在命名卷里，被注入的命令无法触达宿主机。

`v*` Tag 通过 `docker.yml` 发布 `ghcr.io/sakura-del/claimd:latest`、`:<tag>` 和 `:<major.minor>`；每个 PR 都会构建镜像并跑容器冒烟（uid 1000，`claimd`/`git`/`gh`/`claude`/`tini` 均可用）。

## 配置说明

`.claimd.toml` 包含 `[repo]`、`[daemon]`、`[claude]`、`[runner]`、`[triage]`、`[gates]`、`[paths]` 和 `[isolation]`。文档中的标量均可通过 `CLAIMD_*` 环境变量覆盖，例如 `CLAIMD_BASE_BRANCH`、`CLAIMD_MAX_WORKERS`、`CLAIMD_TEST_CMD` 和 `CLAIMD_DB_URL_TEMPLATE`。协作相关键包括 `bot_login`、`auto_assign_bot`、`maintainers`、`trusted_users` 和 `ci_protected_paths`。成本护栏在 `[daemon]`：`max_cost_per_issue_usd` 与 `max_daily_cost_usd`（0 = 不限）；`claimd status` 展示每个任务的 `total_cost_usd` / `total_turns`，以及 daemon 的 24h `daily_cost_usd`。可选的轮转日志文件也在 `[daemon]` 中配置（`log_file`、`log_max_bytes`、`log_backup_count`），可用 `claimd logs [--issue N] [--tail 100] [--follow]` 统一查看 daemon 或单个 Issue 的 worker 日志。完整字段见生成的注释配置和 [`examples/`](./examples/)。

## 多仓库编排

一个 daemon 进程可以同时托管多个仓库，worktree、SQLite 状态与标签彼此隔离。在 `~/.config/claimd/repos.toml` 中登记（也可用 `--manifest` 指定；支持 `CLAIMD_MULTI_CONFIG` 与 `CLAIMD_MAX_TOTAL_WORKERS`）：

```toml
max_total_workers = 4   # 所有仓库共享的全局并发上限
poll_interval_sec = 60

[[repos]]
path = "/home/ylin/dev/repo-a"

[[repos]]
path = "/home/ylin/dev/repo-b"
```

```bash
claimd daemon --multi          # 单进程，共享一个全局 worker 预算
claimd status --all            # 每个仓库一张表 + 总计
claimd status --all --json     # {"manifest", "max_total_workers", "repos": [...], "totals": {...}}
claimd ui --all                # 零依赖只读实时监控面板（默认 http://127.0.0.1:8787）
```

单仓库可直接运行 `claimd ui`（支持 `--host`、`--port`、`--open`、`--manifest`）。远端服务器建议保持默认本地回环绑定（`127.0.0.1:8787`），通过 `ssh -L 8787:127.0.0.1:8787 <host>` 转发到本机浏览器访问。面板严格只读、完全离线运行，支持查看细粒度任务阶段并通过 SSE 实时流式查看 daemon 与单 Issue worker 日志。

每个仓库仍使用自己的 `.claimd.toml`、`state.db` 和 worktree 根目录；`max_workers` 依旧是单仓上限，`max_total_workers` 约束 supervisor 的总派生数。某个仓库的 tick 失败只记日志，不会影响其他仓库。原有单仓命令（`claimd daemon`、`claimd status`）行为不变。

## 护栏与升级协议

| 标签 | 含义 |
| --- | --- |
| `status:claim-ready` | 可原子认领；与 `needs_proposal` 互斥 |
| `status:claimed` / `status:warned` | 活跃租约 / 软租约告警 |
| `status:pr-opened` | 已有 Draft PR，daemon 监视 CI 与评审 |
| `status:needs-decision` | 保留 Worktree，等待人工拍板 |
| `status:failed` | 失败熔断，停止自动重试 |
| `allow:large-diff` | 有意超过 `gates.max_changed_files` |
| `allow:docs` | 允许修改配置的保护路径 |
| `allow:ci` | 允许修改 `.github/` 工作流或 Action（`allow:docs` **不能**代替） |
| `allow:nix` | 开启 Nix 检查时，允许无 hash 更新的 Nix 修改 |
| `mode:plan` | 只读规划；需与 `status:needs-decision` 一起移除才算批准 |
| `ci-broken` | 基准分支 CI 失败的确定性指纹事件 |

恢复挂起 Issue：回复拍板结论、添加必要的 `allow:*`、移除 `status:needs-decision`。任何自动状态流转都不会 Merge PR。

## Runner 适配器

[`src/claimd/runners.py`](./src/claimd/runners.py) 内置零依赖注册表，提供三个后端 —— Claude Code（`claude`，默认）、OpenAI Codex CLI（`codex`）、Google Antigravity CLI（`agy`；旧 `gemini` provider 名自动映射到它）——共用同一接口：

```python
invoke(worktree, prompt, resume_session, env) -> RunnerResult(
    session_id, summary, cost_usd, num_turns, provider
)
```

通过 `[runner].provider` 选择后端；`model`、`timeout_sec`、`max_turns`、`extra_args` 覆盖旧 `[claude]` 值（空 / `0` 回退）。只读通道（`mode:plan` 与 `[triage]`）使用各 CLI 自己的只读模式：Claude 仅给 `READ_ONLY_TOOLS`，Codex 用 `--sandbox read-only`，Antigravity 用 `--mode plan`；Worker 写代码时分别使用 `workspace-write` / `--dangerously-skip-permissions`。

会话按后端隔离：`issue_tasks` 持久化 `(session_provider, session_id)`，切换后端时绝不把旧 CLI 的 session id 传给新后端 —— 原生 resume 停用一次，改为从 `.claimd-handoff.md` 接力上下文。这样避免了跨 CLI 会话静默串号。社区适配器可调用 `register_runner(name, cls)` 注册；`create_runner(..., provider_override=...)` 也让 `[triage].provider` 能用不同后端做交叉评审。

## PyPI 免密钥发布

推送 `v*` 标签后，工作流运行单测、构建 sdist/wheel，并通过 PyPI OIDC Trusted Publishing 发布，无需保存 API Token。首次打标签前，在 PyPI 设置中配置仓库、`.github/workflows/publish.yml`、环境（若使用）和项目名。工作流只授予 `id-token: write` 与 `contents: read`。

## 开发

```bash
python -m unittest discover -s tests -v
python -m pip install -e .
claimd --help
```

测试使用临时本地 Git 仓库，不需要网络、真实 GitHub 仓库、模型调用或第三方 Python 测试依赖。CI 在 Ubuntu 和 Windows 上覆盖 Python 3.11–3.13。

## License

MIT — 见 [LICENSE](./LICENSE)。
