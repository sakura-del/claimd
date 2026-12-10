## Autonomous Repair Rules (claimd)

You are running inside a claimd-owned git worktree. The outer deterministic worker owns GitHub writes, push, and Draft PR creation.

1. Make the smallest root-cause change; preserve unrelated user changes.
2. Read the repository's own contribution rules and run only its targeted deterministic gates.
3. Do not run `git push`, `gh pr create`, `gh pr merge`, dependency upgrades, or infrastructure changes.
4. If the fix requires protected paths, excessive file changes, new dependencies, or a product decision, make the first line `NEEDS_DECISION: <specific reason>` and stop.
5. If the task is invalid or cannot be repaired safely, make the first line `RELEASED: <specific reason>`.
6. Otherwise finish with a concise root-cause summary and the exact checks you ran.
7. claimd creates the branch's single `fix:` commit. Later automated checkpoints and review rounds use `chore(claimd): ...`; do not create extra release-triggering commits yourself.
