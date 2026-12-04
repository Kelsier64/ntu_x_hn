# Exercise the wrapper with local command doubles. No GitHub or Codex CLI.
$ErrorActionPreference = 'Stop'
$wrapper = Join-Path $PSScriptRoot 'codex-task.ps1'
$tempRoot = (Resolve-Path -LiteralPath ([IO.Path]::GetTempPath())).Path
$fixture = Join-Path $tempRoot "codex-task-tests-$([guid]::NewGuid())"
$repo = Join-Path $fixture 'repo'
$fakeCodex = Join-Path $fixture 'fake-codex.ps1'
$brief = Join-Path $fixture 'brief.md'

function git {
    $global:LASTEXITCODE = 0
    switch ($args[2..($args.Count - 1)] -join ' ') {
        'rev-parse --show-toplevel' { return $repo }
        'branch --show-current' { return "codex/$(Split-Path -Leaf $args[1])" }
        default { throw "Unexpected git command: $args" }
    }
}


function Get-Command([string]$Name, [string]$ErrorAction) {
    if ($Name -ne 'codex') { throw "Unexpected command lookup: $Name" }
    [pscustomobject]@{ Source = $fakeCodex }
}

function Invoke-Task([string]$Name, [hashtable]$Options, [string]$ExpectedError) {
    $out = Join-Path $fixture $Name
    $result = & $wrapper -BriefFile $brief -OutDir $out -Effort high @Options
    $exitCode = $LASTEXITCODE
    if ($ExpectedError) {
        if ($exitCode -ne 1 -or ($result -join "`n") -notmatch $ExpectedError -or (Test-Path -LiteralPath $out)) {
            throw "$Name should fail before launch with '$ExpectedError' (exit ${exitCode}): $result"
        }
        return
    }
    if ($exitCode -ne 0 -or $result -notcontains 'fake Codex answer') {
        throw "$Name failed (exit ${exitCode}): $result"
    }
    $log = Get-Content -LiteralPath (Join-Path $out 'codex.log') -Raw
    if (($log -match 'service_tier="?priority') -eq [bool]$Options.NoFast) {
        throw "$Name should pass Fast mode (service_tier=priority) unless -NoFast is given."
    }
    if ($Options.Resume) {
        if ($log -notmatch "fake Codex args: exec resume $($Options.Resume) ") {
            throw "$Name did not resume the requested CLI session."
        }
    }
    Get-Content -LiteralPath (Join-Path $out 'brief-sent.md') -Raw
}

New-Item -ItemType Directory -Path $fixture | Out-Null
try {
    Set-Content -LiteralPath $brief -Value 'Fixture task.'
    Set-Content -LiteralPath $fakeCodex -Value @'
if (-not ($input | Out-String).Contains('Fixture task.')) { throw 'Missing brief on stdin.' }
$answerPath = $args[$args.IndexOf('-o') + 1]
[IO.File]::WriteAllText($answerPath, 'fake Codex answer')
Write-Output "session id: $fixtureSessionId"
Write-Output "fake Codex args: $args"
exit 0
'@

    foreach ($landing in 'main', 'pr') {
        $topic = "fixture-$landing"
        $worktree = Join-Path $repo ".cache/agent-work/$topic"
        New-Item -ItemType Directory -Path $worktree -Force | Out-Null
        $fixtureSessionId = [guid]::NewGuid().ToString()
        $options = @{ Mode = 'write'; Topic = $topic; Landing = $landing }
        $initial = Invoke-Task "$landing-initial" $options
        if ($initial -notmatch [regex]::Escape('scripts/test.ps1 -Setup') -or $initial -notmatch 'AI_MODE=offline') {
            throw 'Write instructions must tell Codex to set up the worktree and stay offline.'
        }
        if ($landing -eq 'main') {
            if ($initial -notmatch 'git push origin HEAD:main' -or $initial -match 'gh pr create|PR_READY') {
                throw 'Main must use the existing direct landing instructions.'
            }
        } elseif ($initial -match 'git push[^\r\n]*HEAD:(?:refs/heads/)?main\b' -or
            $initial -notmatch 'Never push to main' -or
            $initial -notmatch "git push -u origin HEAD:refs/heads/codex/$topic" -or
            $initial -notmatch "gh pr create --base main --head codex/$topic" -or
            $initial -notmatch 'PR: URL') {
            throw 'PR must push only its topic branch, open a PR to main and return the URL.'
        }

        $options.Resume = $fixtureSessionId
        $options.ForceResume = $true
        $resumed = Invoke-Task "$landing-resumed" $options
        if ($resumed -cne $initial) { throw "$landing resume changed the generated instructions." }

        $options.Landing = if ($landing -eq 'main') { 'pr' } else { 'main' }
        Invoke-Task "$landing-mismatch" $options "was started with -Landing $landing"
        $options.Remove('Landing')
        Invoke-Task "$landing-missing-on-resume" $options 'requires -Landing main or -Landing pr'
    }

    $fixtureSessionId = [guid]::NewGuid().ToString()
    $null = Invoke-Task 'no-fast' @{ Mode = 'write'; Topic = 'fixture-main'; Landing = 'main'; NoFast = $true }
    $fixtureSessionId = [guid]::NewGuid().ToString()  # 'unrecorded' needs a session with no landing file
    Invoke-Task 'missing-on-start' @{ Mode = 'write'; Topic = 'fixture-main' } 'requires -Landing main or -Landing pr'
    Invoke-Task 'unrecorded' @{ Mode = 'write'; Topic = 'fixture-main'; Landing = 'main'; Resume = $fixtureSessionId } 'no landing choice recorded'
    Write-Output 'PASS: Fast mode by default and off with -NoFast, both landing choices, same-choice resumes, and refusal of missing or mismatched choices'
} finally {
    $resolved = (Resolve-Path -LiteralPath $fixture).Path
    if ($resolved -eq $fixture -and (Split-Path -Parent $resolved) -eq $tempRoot) {
        Remove-Item -LiteralPath $resolved -Recurse -Force
    }
}
# The last case expects the wrapper to exit 1, and GitHub Actions' pwsh ends the step with the
# leftover $LASTEXITCODE. Every failure above throws, so reaching here means success.
exit 0
