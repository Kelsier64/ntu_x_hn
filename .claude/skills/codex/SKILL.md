---
name: codex
description: Delegate a task to OpenAI Codex (GPT) as a subagent through the Codex desktop app's CLI, so the work runs on the user's ChatGPT quota instead of Claude tokens. Load when a task discussed with the user is settled and you are about to offer Codex, when the user agrees to or asks to "use Codex / GPT / OpenAI", or before briefing, running or checking a Codex run. Fits self-contained tasks — backend modules, bug fixes, tests, refactors, evaluation scripts, data wiring of pages, web research, repo exploration and review. Not for image generation (agy) or design decisions that belong to the user.
---

# Codex as a subagent

Codex is signed in through its desktop app (`~/.codex/auth.json`) and has its own harness in this repo (`AGENTS.md`) with the same rules and Git workflow as CLAUDE.md. Your job is to route, brief and check, not to redo the work: every file you read and every diff you open spends the Claude tokens delegation exists to save.

`scripts/agent/codex-task.ps1` does the whole call. It finds the newest bundled `codex.exe`, sends the brief on stdin as UTF-8, appends a delegation contract for the mode (no questions to the user, a report under 300 words, mode rules and report format), and prints a one-line header plus Codex's final report.

## Ask first

The working loop: discuss the task with the user until it is settled, then ask, then delegate. Never start a Codex run on your own initiative. Once the task is settled, send one `AskUserQuestion` card that names the task and the mode ("Hand <task> to Codex in write mode?"). Offer two options: Codex, and doing it yourself. Put your recommendation first, using the table and the keep-for-yourself list below. Skip the card only when the user already said, for this task, which one does it. One yes covers that task and its follow-up runs, not later tasks. In this project, the standing approval in CLAUDE.md's Delegation section covers every task in docs/PLAN.md: no card, and report at the PLAN.md 1.1 stop points instead of after each run.

## Route

| Task | Mode | Where Codex works |
|---|---|---|
| Web research, cross-checking a search | `research` | empty `-OutDir`, read-only, no repo |
| "Where is X, how does it connect to Y", reviewing a diff or a plan | `read` | repo root, read-only; cannot run tests (uv cannot open its cache, 2026-12-02) |
| Backend module, bug fix, test, refactor, evaluation, page data wiring, docs | `write` | worktree `.cache/agent-work/<topic>` on `codex/<topic>`, with the chosen landing path |

Recommend doing it yourself for work that depends on this conversation's context and cannot be briefed in a page, and for one-line edits cheaper to do than to brief. Design discussion, the user's decisions and the hands-on handoff always stay with you. Split a large task into independent write tasks with separate topics and files; run them in parallel, never two on the same files.

## Brief

Write it to `<scratchpad>\codex-<topic>\brief.md`. Codex sees nothing of this conversation, so include: the goal, the user's decisions that bind the work, constraints, and what done looks like. Name the DESIGN.md sections that apply and the PLAN.md task code (C1, C2...). Codex works from `origin/main`, so push any doc or contract change the task relies on before the run. Don't repeat project rules; Codex reads AGENTS.md, and the script adds the contract. Never put the user's personal details in a brief.

Cost follows the number of Codex turns, because each tool call resends the whole session: in the 2026-11-29 runs, non-cached input was 3-5 times the output. Cut the exploration Codex would otherwise do:

- Name the files to change and the ones to read, with line ranges or function names when you know them.
- State the facts you already established (current values, the cause of a bug, which test covers it), so Codex does not rediscover them.
- Name the tests that cover the change, and say whether the full suite is needed at the end.

## Call

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/agent/codex-task.ps1 -Mode write -Topic <topic> -Landing <main-or-pr> -Effort high -BriefFile "<scratchpad>\codex-<topic>\brief.md" -OutDir "<scratchpad>\codex-<topic>\run1"
```

- Always use `run_in_background` and wait for the notification; waiting costs no tokens. Don't poll, don't read `codex.log` unless the run failed.
- Include the landing choice in the approval for a write run. Pass `-Landing pr` for worktree + PR or `-Landing main` for direct landing. Write mode requires the flag.
- `-OutDir` must be new or empty and outside the repo. Use `run2`, `run3` for follow-ups.
- The header line reports `tokens used` (non-cached input plus output, the figure that draws on the user's quota). Tell the user that figure with each result.
- For a write follow-up that needs the earlier context, pass the same `-Topic` and `-Landing`, plus `-Resume <session id from the header>` and a brief with only the new instruction. If the saved landing choice is missing, start a fresh run with the user's choice. A resume resends the whole earlier session on every turn (a two-file follow-up to a 91-file translation brought the session from 324k to 442k tokens), so the script refuses to resume a session past 150k tokens. Start fresh with a brief that quotes what the earlier run found. Use `-ForceResume` only when that context cannot be briefed. For research and read follow-ups, start a new run that quotes the earlier answer.
- Pick the model per run. The user allows `gpt-6-luna` freely because it is cheap:
  - `-Model gpt-6-luna`: mechanical or bulk work with a clear rule (translation, renames, link and format fixes), web research and repo lookups. Its effort defaults to `xhigh` (the user's choice), so leave `-Effort` off.
  - Default `gpt-6.2-sol`: code, tests, reviews and anything that needs judgment.
- With `gpt-6.2-sol`, `-Effort` is required; pick it per run from the task's difficulty:
  - `medium`: small well-specified fixes, doc edits, and mechanical work that has to stay on sol. Extra effort only adds thinking time.
  - `high`: ordinary features, bug fixes with a known cause, tests, refactors in one system, reviews.
  - `xhigh`: cross-module work, the guard layer, the confirm endpoint's concurrency guarantees, hard bugs with an unknown cause, anything a wrong guess would make expensive.
- Every run uses Fast mode by default: the script passes `service_tier="priority"` (the Codex CLI's name for Fast) whatever `~/.codex/config.toml` says, and the header shows `speed: fast`. Pass `-NoFast` only when the user asks for standard speed; the tier then comes from `config.toml`.
- Wall time follows output volume. Split bulk work across parallel runs with disjoint files, and leave shared fix-ups (such as cross-file links) to one small final run. For docs-only work, say in the brief: no setup, no tests.
- A new worktree has no `node_modules` or venv; the contract tells Codex to run `scripts/test.ps1 -Setup` once. It also has no `.env`, so Codex always runs offline.
- The contract tells Codex to run long commands in the foreground without polling, to test with `-TestFilter`, and to run the full suite at most once at the end. A report that shows otherwise is a brief or contract problem; raise it.
- Git staging, commits and pushes leave the sandbox. Codex requests them and automatic review (`--approve-for-me`) approves them, so a report listing those escalations is normal. Denied reads of the global Git ignore file are harmless noise.

## Check (key points only)

Trust the report's test results and source quotes. Spend tokens only on what a decision or the user's next step rests on:

- **write, Status LANDED**: run `git log --oneline origin/main -5` and `git diff --stat <first>^..<last>` on the reported commits. Read the diff only where the report lists risks or "Beyond the brief" changes, the stat touches code the brief did not name, or it touches `backend/app/schemas.py`, `docs/CONTRACTS.md`, rule scores or thresholds in `guard/`, the confirm endpoint, or the agent's tool list. Then `git fetch` and `git merge --ff-only origin/main` here when this checkout has no unpushed commits.
- **write, Status PR_READY**. Verify the reported PR targets `main` from `codex/<topic>` and relay its link. Keep the worktree for follow-ups and merge only when the user approves.
- **write, BLOCKED or NEEDS_DECISION**: relay the blocker or the decision to the user (an `AskUserQuestion` card for a decision), then resume with the answer.
- **research / read**: check only the one or two claims a decision rests on (open the quoted source, or the cited file:line).
- Relay every user-visible "Beyond the brief" change (card text, API fields, scores) to the user; Codex decided it without them.
- Tell the user which points you checked and that the rest is Codex's report, unchecked. Pass on its hands-on checklist.

## Clean up

After a write task lands on `main`, its PR merges, or the task is abandoned, run `git worktree remove .cache/agent-work/<topic>` and `git branch -D codex/<topic>`. These are yours to remove because the script created them. Leave other worktrees alone.

## Troubleshooting

- `codex-task: Codex CLI not found`: the user must install or open the Codex desktop app once.
- Sign-in or quota errors in the log: the user fixes them in the Codex app.
- A sandbox or approval denial in the report: tell the user the exact command. Never add `--dangerously-bypass-approvals-and-sandbox`.
- The `computer_use.windows.always_allowed_app_ids` warning comes from the user's `config.toml` and is harmless.
