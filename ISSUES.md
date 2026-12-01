# Open issues

- **Codex sandbox leaves undeletable folders.** A write-mode run creates `.cache/agent-work/<topic>/.cache/pytest-tmp` with an ACL the host user cannot delete (Access denied), so `git worktree remove` fails after the task lands (seen for c2-guard, 2026-12-02). The folders are under ignored `.cache/` and harmless; `git worktree prune` clears the Git side. Unknown: whether deleting needs `takeown` with admin rights.
