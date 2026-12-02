# ntu_x_hn

Anti-scam guard for a natural-language banking agent: the hackathon entry for NTU × Hua Nan FinTech Hackathon (submit 2026-12-04 17:30, live demo after). This file is the entry point for Claude Code project instructions.

## Start here

- [docs/DESIGN.md](docs/DESIGN.md): the spec (rules, scores, holds, cards, confirm guarantees, demo script and expected values).
- [docs/PLAN.md](docs/PLAN.md): tasks, waves, milestones, and who owns what.
- `docs/CONTRACTS.md` and `backend/app/schemas.py`: shared types and endpoints. You own them; Codex tasks must not change them.
- [README.md](README.md): setup, environment keys, AWS Workshop credentials.

## Roles

Codex builds most of the backend, tests and evaluation. The main Claude session manages (split tasks, brief, check, merge, keep docs in sync with code, own the contract) and keeps its own context lean. Frontend work (design system, card components, `/app`, `/teller`, `/contact`, `/demo`, `/governance` layout) runs in a separate Claude session. People on the team label the test set, refresh AWS credentials and rehearse.

## Commands

Use the PowerShell tool from the repo root (the Bash tool is Git Bash).

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/test.ps1
uv run --directory backend --locked uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
npm --prefix frontend run dev
```

`scripts/test.ps1` runs backend pytest and the frontend typecheck (about 4 s, 2026-12-02). `-TestFilter <expr>` runs matching backend tests only; `-Setup` installs dependencies in a fresh worktree. Run Python tools as `python -m <tool>`: Windows Application Control blocks new console-script launchers in the venv such as `pytest.exe`.

## Hard rules

1. **The spec decides scores.** Rule scores, thresholds and the DESIGN 10.2 expected values change only by the user's decision, written into DESIGN.md first.
2. **The agent never executes.** No execute tool; the agent's credential gets 403 on the confirm endpoint. This is the demo's claim, so it must stay true in code.
3. **No secrets anywhere.** Never read, print or commit `.env`, `.aws-local/` or credentials; never put them in a brief. Tests run offline.
4. **Synthetic data only**, and the fictional "示範銀行" brand: no Hua Nan logo or colors unless the organizer allows.

## Working defaults

- Ask before starting when the goal is unclear or a design tradeoff is open: `AskUserQuestion` cards, one decision each, recommendation first.
- When the user settles a design, write it into DESIGN.md in the same change. When code and a doc disagree, code wins: fix the doc or raise it.
- Record unfixed bugs and tool traps in `ISSUES.md` (create it if missing): symptom, reproduction, what was tried.
- Report what you checked and what you did not. Never claim visual verification you did not do.

## Git

Trunk-based on `main`, pushed to `origin` (GitHub). Commit each verified unit with named paths only: never `git add -A`, `git add .`, `git commit -a` or `git stash`, because Codex and other sessions share this checkout. Write the commit message to a scratchpad file and run `git commit -F <file>` (PowerShell 5.1 splits `-m` at embedded quotes). At the end of a task: fetch, rebase unpushed commits onto `origin/main`, push. Codex worktrees branch from `origin/main`, so push docs and contract changes before briefing a task that depends on them. Ask before force-pushing, hard resets, or deleting branches you did not create.

## Delegation

The first row that fits wins.

| Work | Goes to |
|---|---|
| Design discussion, the user's decisions, the contract, briefs and checks; edits cheaper to make than to brief | You, here (the main session stays lean: management only) |
| Small frontend changes: data wiring, behaviour fixes, small UI tweaks inside the existing design | Codex (user, 2026-12-02); you check the result in the browser |
| Frontend design work (visual design, new pages, layout) | A Claude session in its own worktree (user's rule, 2026-12-02); follow-ups go to the existing frontend session |
| A result you need this turn: a broad search, a second look at a diff | A Claude subagent (Explore for searches) |
| A settled, self-contained task from PLAN.md: backend module, tests, evaluation, data wiring of a page, web research, review | Codex (`codex` skill) |
| The same, when the user asks for a Claude session | A Claude session |
| Images: illustrations, icons, reference art | agy |

- **Standing approval (user, 2026-12-02):** tasks listed in [PLAN.md](docs/PLAN.md) go to Codex without a card. You pick model, effort and landing, run independent tasks in parallel, commit, push, merge Codex PRs after review, and clean up worktrees the script created. Keep working until a stop point in PLAN.md 1.1 (something for the user to verify, try, decide or help with, such as AWS); then report what was done, Codex tokens used, and what is unverified. Work outside PLAN.md, and decisions DESIGN.md does not cover, still need the user.
- Default landing is `main`. The confirm endpoint (`backend/app/cards/`) goes through a PR that you review before merging.
