# syntax=docker/dockerfile:1
#
# claimd runtime image: Python 3.12 + git + GitHub CLI + Node.js 22 + Claude Code.
# The container is intentionally pinned to a non-root uid (1000) because the
# agent runner must be able to write only inside /data.
FROM python:3.12-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        tini git curl ca-certificates gnupg \
    && rm -rf /var/lib/apt/lists/*

# GitHub CLI (official apt repository)
RUN curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
        -o /usr/share/keyrings/githubcli-archive-keyring.gpg \
    && chmod go+r /usr/share/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
        > /etc/apt/sources.list.d/github-cli.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends gh \
    && rm -rf /var/lib/apt/lists/*

# Node.js 22 LTS (official NodeSource repository) + Claude Code CLI
RUN curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && npm install -g @anthropic-ai/claude-code \
    && npm cache clean --force \
    && rm -rf /var/lib/apt/lists/*

# Unprivileged runtime user; /data holds the clone, worktrees and agent home.
RUN groupadd -g 1000 claimd \
    && useradd -m -u 1000 -g 1000 -s /bin/bash claimd \
    && mkdir -p /data/repo-base /data/worktrees \
    && chown -R claimd:claimd /data

WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir .

COPY docker/entrypoint.sh /usr/local/bin/claimd-entrypoint.sh
RUN chmod 755 /usr/local/bin/claimd-entrypoint.sh

USER claimd

ENV CLAIMD_REPO_ROOT=/data/repo-base \
    CLAIMD_WORKTREE_ROOT=/data/worktrees \
    HOME=/home/claimd

WORKDIR /data

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/claimd-entrypoint.sh"]
CMD ["daemon"]
