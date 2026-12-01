# ntu_x_hn Codex Guide

Anti-scam guard for a natural-language banking agent, built for the NTU × Hua Nan FinTech Hackathon (demo 2026-12-04). Exclude `CLAUDE.md` and `.claude/` from routine reads; the other harness maintains them.

## Start here

- [docs/DESIGN.md](docs/DESIGN.md) is the spec: rules R01–R16, scores, holds, cards, the confirm endpoint guarantees (7.2) and the demo scenarios with their expected scores (10.2). The brief names the sections that apply; read those, not the whole file.
- [docs/PLAN.md](docs/PLAN.md) lists the tasks, waves and who owns which directory. `docs/CONTRACTS.md` and `backend/app/schemas.py` hold the shared types and endpoints once they exist.
- Verify current behavior in code. When code and DESIGN.md disagree, report it instead of silently picking one.

| Path | Holds |
|---|---|
| `backend/app/core/` | Simulated core banking, SQLite schema, seed data, simulated clock, reset |
| `backend/app/guard/` | Three-layer evaluation, rules, holds. Pure functions: no database, network or clock reads |
| `backend/app/cards/`, `verify/` | Cards, the confirm endpoint, simulated OTP |
| `backend/app/agent/` | Bedrock Converse tool loop, tools, offline scripted mode |
| `backend/app/cases/`, `scam/` | Teller cases, audit log; screenshot analysis |
| `backend/tests/` | pytest tests |
| `eval/` | Test set, four-version comparison, metrics |
| `frontend/` | Next.js. Visual design and components belong to Claude; change them only when the brief asks |

## Project rules

- Scores, thresholds and the expected values in DESIGN 10.2 come from the spec. Never change them to make a test pass; report NEEDS_DECISION.
- The agent service has read and propose rights only. Never add an execute tool or give the agent's credential access to the confirm endpoint.
- `backend/app/schemas.py` and `docs/CONTRACTS.md` are the shared contract, owned by the lead. Do not change them; report what you need changed.
- Never create, read or print `.env`, `.aws-local/` or credentials. Tests run with `AI_MODE=offline` and a temporary SQLite file (`backend/tests/conftest.py`); never call Bedrock or AWS in tests.
- Synthetic data only. Do not put OTP codes in logs, the conversation record or model input.
- Python goes through uv: `uv run --directory backend --locked python -m <module>`. Use `python -m`, not console-script launchers (`pytest.exe` and similar): Windows Application Control blocks new launchers inside the venv (os error 4551). Add dependencies with `uv add --directory backend`; never install globally.
- Keep scratch files, logs and captures under `.cache/` or another ignored path.

## Git

- Trunk-based: finished, verified work lands on `origin/main`. For a delegated write task, follow the landing choice that `scripts/agent/codex-task.ps1` gives in the contract.
- Stage named paths only. Never `git add -A`, `git add .`, `git commit -a` or `git stash`: other sessions may have uncommitted work in the same checkout.
- One topic per commit; put test results and what was not verified in the message.
- Ask before force-pushing, hard resets, rewriting pushed commits, switching branches, or deleting branches or worktrees you did not create.

## Work and verify

- `scripts/test.ps1 -Setup` once in a new worktree. Then `scripts/test.ps1 -TestFilter <pytest -k expression>` for the tests that cover the change; the full `scripts/test.ps1` (pytest plus frontend typecheck) at most once at the end.
- Each guarantee in DESIGN 7.2 and each expected value in 10.2 gets its own named test.
- When you hit a bug, flaky test or wrong behavior and do not fix it in this task, add it to `ISSUES.md` (create it if missing): symptom, how to reproduce, what you tried, what is unknown.
