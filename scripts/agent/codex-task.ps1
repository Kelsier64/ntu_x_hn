<#
.SYNOPSIS
Delegates one task to the Codex CLI and prints Codex's final report.

.DESCRIPTION
Finds the Codex CLI that ships with the Codex desktop app and runs `codex exec`
non-interactively with live web search. The brief is read from a file and sent
on stdin as UTF-8, so quotes and non-ASCII text survive Windows PowerShell 5.1.
A mode-specific delegation contract is appended to the brief, so the caller
only writes the task itself.

Modes:
  research  Read-only, ephemeral, inside the empty -OutDir (no repo access).
  read      Read-only, ephemeral, inside the repository root: exploration, review.
  write     Workspace-write, inside the worktree .cache/agent-work/<Topic> on
            branch codex/<Topic> (created from a fresh origin/main if missing).
            -Landing main pushes verified work to origin/main. -Landing pr
            pushes the topic branch and reports the PR URL.

-Landing is required for write mode, including -Resume. Resumes must match
the recorded choice for that session in the topic's worktree.
-Resume refuses a session that has already used more than 150k tokens, because
every turn resends it; start a fresh run instead, or pass -ForceResume.
The printed header includes the run's token total.

Writes into -OutDir (new or empty, outside the repository):
  answer.md   Codex's final message (also printed)
  codex.log   full console output

Model defaults to gpt-6.2-sol. -Effort (medium, high or xhigh) is required, so
the caller picks it per task instead of inheriting ~/.codex/config.toml;
with -Model gpt-6-luna it defaults to xhigh.

Runs use Fast mode (service_tier="priority") by default, whatever
~/.codex/config.toml says. -NoFast drops the override, so the tier comes from
config.toml.

Exit code: 0 when Codex finished; otherwise Codex's exit code, or 1 for a setup error.

.EXAMPLE
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/agent/codex-task.ps1 -Mode write -Topic dust-fix -Landing pr -Effort high -BriefFile <scratchpad>\codex-dust-fix\brief.md -OutDir <scratchpad>\codex-dust-fix\run1
#>
param(
    [ValidateSet('research', 'read', 'write')][string]$Mode = 'research',
    [string]$BriefFile,
    [string]$OutDir,
    [string]$Topic,
    [string]$Resume,
    [string]$Model = 'gpt-6.2-sol',
    [ValidateSet('', 'medium', 'high', 'xhigh')][string]$Effort = '',
    [switch]$ForceResume,
    [switch]$NoFast,
    [switch]$Locate,
    [ValidateSet('main', 'pr')][string]$Landing
)

# A resume resends the whole earlier session on every turn, so past this size a fresh run is cheaper.
$resumeTokenLimit = 150000

$ErrorActionPreference = 'Stop'

function Find-CodexCli {
    $onPath = Get-Command codex -ErrorAction SilentlyContinue
    if ($onPath) { return $onPath.Source }
    # Candidates: CLIs the desktop app unpacked under hash-named folders, and the one inside the
    # app package. An unpacked copy can be left behind by an app update (2026-11-30: unpacked
    # 0.167 from 11-10 against packaged 0.171), and the server hides newer models from old
    # clients, so take the newest file of all of them.
    $candidates = @(Get-ChildItem "$env:LOCALAPPDATA\OpenAI\Codex\bin\*\codex.exe" -ErrorAction SilentlyContinue)
    $pkg = Get-AppxPackage OpenAI.Codex -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($pkg) {
        $packaged = Join-Path $pkg.InstallLocation 'app\resources\codex.exe'
        if (Test-Path $packaged) { $candidates += Get-Item $packaged }
    }
    $newest = $candidates | Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if ($newest) { return $newest.FullName }
    return $null
}

function Stop-Setup([string]$message) {
    Write-Output "codex-task: $message"
    exit 1
}

# Tokens a saved session has billed so far (non-cached input plus output), or $null when unknown.
function Get-SessionTokens([string]$sessionId) {
    $file = Get-ChildItem "$env:USERPROFILE\.codex\sessions" -Recurse -Filter "rollout-*$sessionId.jsonl" -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if (-not $file) { return $null }
    $last = Select-String -Path $file.FullName -SimpleMatch '"total_token_usage"' | Select-Object -Last 1
    if (-not $last) { return $null }
    $usage = ($last.Line | ConvertFrom-Json).payload.info.total_token_usage
    return [int64]$usage.input_tokens - [int64]$usage.cached_input_tokens + [int64]$usage.output_tokens
}
$missingCli = 'Codex CLI not found. Install or open the Codex desktop app once, or put codex on PATH.'
if ($Locate) {
    $codex = Find-CodexCli
    if (-not $codex) { Stop-Setup $missingCli }
    Write-Output $codex
    exit 0
}

if ($Mode -eq 'write') {
    if (-not $Landing) { Stop-Setup 'write mode requires -Landing main or -Landing pr, including when resuming.' }
    $Landing = $Landing.ToLowerInvariant()
    if (-not $Topic -or $Topic -notmatch '^[a-z0-9][a-z0-9-]{1,40}$') {
        Stop-Setup 'write mode needs -Topic: lowercase letters, digits and dashes.'
    }
} elseif ($Landing -or $Resume) {
    Stop-Setup '-Landing and -Resume are only supported in write mode.'
}

if (-not $BriefFile -or -not (Test-Path $BriefFile)) { Stop-Setup "brief file not found: $BriefFile" }
if (-not $OutDir) { Stop-Setup '-OutDir is required.' }
if (-not $Effort -and $Model -eq 'gpt-6-luna') { $Effort = 'xhigh' }
if (-not $Effort) { Stop-Setup '-Effort medium|high|xhigh is required: pick it for this task.' }
$repoRoot = (git -C $PSScriptRoot rev-parse --show-toplevel 2>$null)
if (-not $repoRoot) { Stop-Setup 'cannot find the repository root.' }
$repoRoot = $repoRoot -replace '/', '\'

if ($Mode -eq 'write') {
    $workDir = Join-Path $repoRoot ".cache\agent-work\$Topic"
    $branch = "codex/$Topic"
    $sessionDir = Join-Path $workDir '.cache\codex-task-sessions'
    if ($Resume) {
        $sessionId = [guid]::Empty
        if (-not [guid]::TryParseExact($Resume, 'D', [ref]$sessionId)) {
            Stop-Setup '-Resume needs the session ID from the Codex header.'
        }
        $Resume = $sessionId.ToString()
        if (-not (Test-Path -LiteralPath $workDir -PathType Container)) {
            Stop-Setup "worktree to resume is missing: $workDir"
        }
        $landingFile = Join-Path $sessionDir "$Resume.landing"
        if (-not (Test-Path -LiteralPath $landingFile -PathType Leaf)) {
            Stop-Setup "no landing choice recorded for session $Resume on topic $Topic. Check the topic and session ID, or start a fresh run with -Landing."
        }
        $recordedLanding = [IO.File]::ReadAllText($landingFile).Trim()
        if ($recordedLanding -cnotin @('main', 'pr')) {
            Stop-Setup "invalid landing choice recorded for session $Resume. Start a fresh run with -Landing."
        }
        if ($Landing -ne $recordedLanding) {
            Stop-Setup "session $Resume was started with -Landing $recordedLanding. Resume with the same choice."
        }
        if (-not $ForceResume) {
            $spent = Get-SessionTokens $Resume
            if ($spent -gt $resumeTokenLimit) {
                Stop-Setup ("session $Resume has already used {0:N0} tokens (limit {1:N0}). Start a fresh run whose brief quotes what the earlier run found, or pass -ForceResume." -f $spent, $resumeTokenLimit)
            }
        }
    }
}

$codex = Find-CodexCli
if (-not $codex) { Stop-Setup $missingCli }

$OutDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutDir)
$repoPrefix = $repoRoot.TrimEnd('\') + '\'
if (($OutDir.TrimEnd('\') + '\').StartsWith($repoPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
    Stop-Setup "OutDir must be outside the repository ($repoRoot). Use the session scratchpad."
}
if ((Test-Path $OutDir) -and (Get-ChildItem $OutDir -Force | Select-Object -First 1)) {
    Stop-Setup "OutDir must be empty or new: $OutDir"
}
New-Item -ItemType Directory -Force $OutDir | Out-Null

$common = @"


---
Delegation contract (from the agent that sent this task):
- You are a delegate. The user is not available to answer questions during this run. Make reasonable choices, and list each assumption in your report.
- End with a final report under 300 words. It is the only part the sending agent reads, so put every result there.
- Keep turns few: every tool call resends this whole conversation. Start from the files the brief names, batch several reads into one command, and read beyond them only when the task needs it.
- Run long commands (tests, installs, builds) in the foreground with a timeout long enough for them to finish. Never start one in the background and poll its logs or result files.
"@

switch ($Mode) {
    'research' {
        $workDir = $OutDir
        $contract = @"
- Use live web search. Do not read or change local files.
- Report findings as bullets. Give each one a source URL, the source's date when shown, and a short verbatim quote (under 25 words) that supports it. Mark anything you could not confirm as unconfirmed, and name conflicts between sources instead of silently picking one.
"@
    }
    'read' {
        $workDir = $repoRoot
        $contract = @"
- Read-only task in this repository. Do not change, stage or commit anything.
- Back every claim about the code with a file:line reference. Mark guesses as guesses.
"@
    }
    'write' {
        if (-not (Test-Path -LiteralPath $workDir -PathType Container)) {
            if ($Resume) { Stop-Setup "worktree to resume is missing: $workDir" }
            git -C $repoRoot fetch --quiet origin
            if ($LASTEXITCODE -ne 0) { Stop-Setup 'git fetch failed.' }
            git -C $repoRoot worktree add --quiet $workDir -b $branch origin/main
            if ($LASTEXITCODE -ne 0) { Stop-Setup "git worktree add failed for $workDir ($branch)." }
            Write-Output "Created worktree $workDir on $branch (run scripts/test.ps1 -Setup there once)."
        }
        $currentBranch = git -C $workDir branch --show-current
        if ($LASTEXITCODE -ne 0 -or $currentBranch -cne $branch) {
            Stop-Setup "expected worktree $workDir on branch $branch."
        }

        if ($Landing -eq 'pr') {
            $landingContract = @"
- The user chose worktree + PR. This choice governs landing for this session. Never push to main or merge the PR.
- When done and verified, commit and fetch origin. Rebase onto a fresh origin/main before the first push. If the topic branch has been pushed before, merge origin/main into it instead of rebasing.
- Push only the topic branch with git push -u origin HEAD:refs/heads/$branch. Open the PR with gh pr create --base main --head $branch and include what changed, test results, and what was not verified. Reuse the URL if that PR is already open. Return the PR URL and leave the worktree in place.
"@
            $statusOptions = 'PR_READY | BLOCKED | NEEDS_DECISION'
            $prReport = "`n  PR: URL (required for PR_READY)"
        } else {
            $landingContract = @"
- The user chose to land directly on origin/main without a PR.
- When done and verified: commit, git fetch, rebase onto origin/main, git push origin HEAD:main.
"@
            $statusOptions = 'LANDED | BLOCKED | NEEDS_DECISION'
            $prReport = ''
        }
        $contract = @"
- The user approved this delegation in the worktree $workDir on branch $branch. Do not create other worktrees or switch branches.
- Follow AGENTS.md: project rules, smallest tests that cover the change, ISSUES.md for problems you leave behind, one topic per commit with only its own paths staged.
- A new worktree has no dependencies: run scripts/test.ps1 -Setup once before the first test. It has no .env either, so the backend runs with AI_MODE=offline; never call Bedrock or AWS, and never create or read .env or .aws-local.
- Test with scripts/test.ps1 -TestFilter <pytest -k expression> for the tests that cover the change. Run the full suite at most once, as the last check before committing, and only when the change touches shared code (backend/app/schemas.py, backend/app/core/, backend/app/guard/) or the brief asks for it. When a full run fails, rerun only the failing tests while you fix them.
$landingContract
- Do not push, and report instead, when a relevant test fails, a rebase or merge conflicts, the task needs a design decision or a large architecture change, or it would change backend/app/schemas.py or docs/CONTRACTS.md (the shared contract that the frontend and other tasks build on).
- Report format:
  Status: $statusOptions$prReport
  Commits: hash and subject of each
  Changed: files, one line each on what changed
  Beyond the brief: each behavior you changed that the brief did not ask for (to make tests pass or fix something you found), user-visible changes first (card text, API fields, scores, rule thresholds); otherwise "none"
  Tests: each command run and its pass/fail result
  Not verified: what still needs checking, including a hands-on checklist for the user when screens or demo flow changed
  Risks: shared contracts or guard rules and scores touched; otherwise "none"
  Assumptions and ISSUES.md entries
"@
    }
}

$briefPath = Join-Path $OutDir 'brief-sent.md'
$brief = (Get-Content -Raw -Encoding utf8 $BriefFile).TrimEnd() + $common + "`n" + $contract
[System.IO.File]::WriteAllText($briefPath, $brief, [System.Text.UTF8Encoding]::new($false))

$answer = Join-Path $OutDir 'answer.md'
$log = Join-Path $OutDir 'codex.log'

$sandbox = if ($Mode -eq 'write') { 'workspace-write' } else { 'read-only' }
# uv and npm keep their package caches under LocalAppData, outside the worktree, so the write sandbox
# must allow them. Git writes (index.lock, commits, push) stay protected by Codex and go through
# automatic approval review, which approved them in the 2026-11-29 smoke test.
$extraRoots = @("$env:LOCALAPPDATA\uv", "$env:LOCALAPPDATA\npm-cache")
if ($Resume) {
    $codexArgs = @('exec', 'resume', $Resume, '-c', "sandbox_mode=`"$sandbox`"")
    if ($Mode -eq 'write') {
        $roots = ($extraRoots + $workDir | ForEach-Object { "'" + $_ + "'" }) -join ', '
        $codexArgs += @('-c', 'approvals_reviewer="guardian_subagent"', '-c', "sandbox_workspace_write.writable_roots=[$roots]")
    }
} elseif ($Mode -eq 'write') {
    # --approve-for-me implies the workspace-write sandbox and routes escalations to automatic review.
    $codexArgs = @('exec', '--approve-for-me', '-C', $workDir)
    foreach ($root in $extraRoots) {
        New-Item -ItemType Directory -Force $root | Out-Null
        $codexArgs += @('--add-dir', $root)
    }
} else {
    $codexArgs = @('exec', '-s', $sandbox, '-C', $workDir)
}
$codexArgs += @('-c', 'web_search="live"', '--skip-git-repo-check', '-o', $answer)
if ($Mode -ne 'write') { $codexArgs += '--ephemeral' }
if ($Model) { $codexArgs += @('-m', $Model) }
if ($Effort) { $codexArgs += @('-c', "model_reasoning_effort=`"$Effort`"") }
# Fast mode is the "priority" service tier in the Codex CLI.
if (-not $NoFast) { $codexArgs += @('-c', 'service_tier="priority"') }
$codexArgs += '-'

$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

Push-Location $workDir
try {
    $ErrorActionPreference = 'Continue'  # Codex writes progress to stderr
    Get-Content -Raw -Encoding utf8 $briefPath | & $codex @codexArgs 2>&1 |
        ForEach-Object { "$_" } | Where-Object { $_ -ne 'System.Management.Automation.RemoteException' } |
        Out-File -Encoding utf8 $log
    $code = $LASTEXITCODE
} finally {
    Pop-Location
}

$header = Select-String -Path $log -Pattern '^(model|reasoning effort|session id): ' | ForEach-Object { $_.Line }
if ($Mode -eq 'write' -and -not $Resume) {
    $sessionLine = $header | Where-Object { $_ -like 'session id: *' } | Select-Object -First 1
    $sessionId = [guid]::Empty
    if ($sessionLine -and [guid]::TryParseExact($sessionLine.Substring('session id: '.Length).Trim(), 'D', [ref]$sessionId)) {
        New-Item -ItemType Directory -Force -Path $sessionDir | Out-Null
        [IO.File]::WriteAllText((Join-Path $sessionDir "$sessionId.landing"), $Landing)
    } elseif ($code -eq 0) {
        Write-Warning 'Codex did not print a valid session ID. This run cannot be resumed through codex-task.ps1.'
    }
}
$searches = @(Select-String -Path $log -Pattern '^web search: .+').Count
# Codex prints "tokens used" and the running session total (non-cached input plus output) on the next line.
$tokens = Select-String -Path $log -Pattern '^tokens used' -Context 0, 1 | Select-Object -Last 1 |
    ForEach-Object { ($_.Context.PostContext -join '').Trim() }
if (-not $tokens) { $tokens = 'unknown' }
$speed = if ($NoFast) { 'speed: config.toml' } else { 'speed: fast' }
Write-Output ("Codex {0} | {1} | {5} | tokens used: {2} | web searches: {3} | log: {4}" -f $Mode, ($header -join ' | '), $tokens, $searches, $log, $speed)

if ($code -ne 0 -or -not (Test-Path $answer) -or -not (Get-Content -Raw $answer)) {
    Write-Output "Codex failed (exit $code). Last log lines:"
    Get-Content $log -Tail 20
    if ($code -eq 0) { $code = 1 }
    exit $code
}

Get-Content -Raw -Encoding utf8 $answer
exit 0
