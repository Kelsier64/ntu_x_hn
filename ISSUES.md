# Open issues

- **F2 shows a hold notice for every HTTP 409.** Confirm a superseded card to get `detail.code: card_closed`, or confirm after a formal-alert listing to get a rejected info card. The handler in `frontend/app/app/page.tsx` shows the same hold notice for both and only reads `detail.cards`. C3 verified the API responses and left the frontend handler to F2. Browser rendering has not been checked.

- **Codex sandbox leaves undeletable folders.** A write-mode run creates `.cache/agent-work/<topic>/.cache/pytest-tmp` with an ACL the host user cannot delete (Access denied), so `git worktree remove` fails after the task lands (seen for c2-guard, 2026-12-02). The folders are under ignored `.cache/` and harmless; `git worktree prune` clears the Git side. Unknown: whether deleting needs `takeown` with admin rights.
