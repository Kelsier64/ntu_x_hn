# Open issues

- **The scam-check shortcut mentions screenshots before C9 is wired into chat.** Tap 「這是詐騙嗎？」 in `/app`, then tap the screenshot icon. The icon has no handler, and `POST /chat` with both `text` and `attachment_id` returns the SSE error `attachment_unavailable`. C11 checked the composer and chat handler and covered the offline prompt in tests. C9's screenshot handoff remains pending.

- **The teller console still sends the old release request.** Open a held scam case in `/teller` and click release. The current frontend request omits `proposal_version` and the backend returns 422. The C6 endpoint tests verify that including the version allows release. Frontend integration timing is unconfirmed.

- **Care follow-up has no scam knowledge base.** DESIGN 5.6 calls for a `search_scam_kb` follow-up after suspicious answers. Submit a company claim for a bank-verified personal account to see the teller callback cards and case. The existing agent tool allowlist has no KB tool. C5 reuses the normal chat turn for free text. KB ownership and delivery timing are unconfirmed.

- **Codex sandbox leaves undeletable folders.** A write-mode run creates `.cache/agent-work/<topic>/.cache/pytest-tmp` with an ACL the host user cannot delete (Access denied), so `git worktree remove` fails after the task lands (seen for c2-guard, 2026-12-02). The folders are under ignored `.cache/` and harmless; `git worktree prune` clears the Git side. Running `scripts/test.ps1` in such a worktree afterwards fails setup with 17 errors (pytest cannot clear the old basetemp); workaround for review runs: `uv run --directory <worktree>/backend --locked python -m pytest -q --basetemp=<fresh path>` (C3 review, 2026-12-02). Unknown: whether deleting needs `takeown` with admin rights.
