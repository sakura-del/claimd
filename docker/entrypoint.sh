#!/usr/bin/env bash
# claimd container entrypoint: prepare git identity, authenticate the GitHub CLI,
# clone the target repository on first boot, then hand over to the claimd CLI.
set -euo pipefail

REPO_ROOT="${CLAIMD_REPO_ROOT:-/data/repo-base}"
WORKTREE_ROOT="${CLAIMD_WORKTREE_ROOT:-/data/worktrees}"
GIT_NAME="${CLAIMD_GIT_USER_NAME:-claimd-bot}"
GIT_EMAIL="${CLAIMD_GIT_USER_EMAIL:-claimd-bot@users.noreply.github.com}"

export CLAIMD_REPO_ROOT="$REPO_ROOT"
export CLAIMD_WORKTREE_ROOT="$WORKTREE_ROOT"

mkdir -p "$REPO_ROOT" "$WORKTREE_ROOT"

git config --global user.name "$GIT_NAME"
git config --global user.email "$GIT_EMAIL"
git config --global --add safe.directory "$REPO_ROOT"
git config --global --add safe.directory "$WORKTREE_ROOT"

TOKEN="${GH_TOKEN:-${GITHUB_TOKEN:-}}"
if [ -n "$TOKEN" ]; then
  export GH_TOKEN="$TOKEN"
  if ! gh auth setup-git >/dev/null 2>&1; then
    echo "claimd: warning: gh auth setup-git failed; git push may need credentials" >&2
  fi
fi

if [ ! -d "$REPO_ROOT/.git" ]; then
  if [ -z "${CLAIMD_GITHUB_REPO:-}" ]; then
    cat >&2 <<'EOF'
claimd: $CLAIMD_REPO_ROOT is not a git repository and CLAIMD_GITHUB_REPO is unset.

Either mount/clone a repository at $CLAIMD_REPO_ROOT, or set:
  CLAIMD_GITHUB_REPO=owner/repo   (and GH_TOKEN for private repositories)
EOF
    exit 1
  fi
  echo "claimd: cloning $CLAIMD_GITHUB_REPO into $REPO_ROOT"
  gh repo clone "$CLAIMD_GITHUB_REPO" "$REPO_ROOT"
fi

exec claimd -C "$REPO_ROOT" "$@"
