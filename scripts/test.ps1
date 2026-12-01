<#
.SYNOPSIS
Runs the project's automated checks: backend pytest and frontend typecheck.

.DESCRIPTION
Run from any directory; paths resolve from the repository root.

  -Setup         Install dependencies first (uv sync, npm ci). Needed once in a new worktree.
  -TestFilter    Run only the backend tests matching this pytest -k expression; skips the frontend.
  -Only          backend or frontend, to run one side.

Tests always run with AI_MODE=offline and a temporary SQLite file (backend/tests/conftest.py),
so they never call AWS and never touch the demo database.

Exit code: 0 when every selected check passed; otherwise the first failing check's exit code.

.EXAMPLE
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/test.ps1 -TestFilter confirm
#>
param(
    [switch]$Setup,
    [string]$TestFilter,
    [ValidateSet('', 'backend', 'frontend')][string]$Only = ''
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$runBackend = $Only -ne 'frontend'
$runFrontend = $Only -ne 'backend' -and -not $TestFilter

function Invoke-Step([string]$name, [scriptblock]$command, [int[]]$okCodes = @(0)) {
    Write-Output "== $name"
    & $command
    $code = $LASTEXITCODE
    if ($code -notin $okCodes) {
        Write-Output "FAIL: $name (exit $code)"
        exit $code
    }
}

Push-Location $root
try {
    if ($Setup) {
        Invoke-Step 'setup backend (uv sync)' { uv sync --directory backend --locked }
        Invoke-Step 'setup frontend (npm ci)' { npm --prefix frontend ci --no-audit --no-fund }
    }
    if ($runBackend) {
        # pytest's --basetemp (backend/pyproject.toml) needs the ignored .cache/ parent to exist.
        New-Item -ItemType Directory -Force (Join-Path $root '.cache') | Out-Null
        # `python -m pytest`, not the pytest.exe launcher: Windows Application Control blocks
        # console-script launchers inside the venv (os error 4551, 2026-12-02).
        $pytestArgs = @('run', '--directory', 'backend', '--locked', 'python', '-m', 'pytest', '-q')
        if ($TestFilter) { $pytestArgs += @('-k', $TestFilter) }
        # Exit 5 means no test matched; report it instead of passing silently.
        Invoke-Step 'backend pytest' { uv @pytestArgs } @(0, 5)
        if ($LASTEXITCODE -eq 5) { Write-Output 'WARN: no backend test matched.' }
    }
    if ($runFrontend) {
        Invoke-Step 'frontend typecheck' { npm --prefix frontend run typecheck --silent }
    }
    Write-Output 'PASS'
} finally {
    Pop-Location
}
