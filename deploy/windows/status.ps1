<#
.SYNOPSIS
    Fase 7, section 13 — operator-facing status: supervisor state + ops.diagnostics.

.DESCRIPTION
    Two independent views, printed together:
      1. The supervisor's own OS-process view (STARTING/HEALTHY/DEGRADED/
         STOPPING/STOPPED/UNHEALTHY, PID, restart count) from
         <StateDir>\worker.state.json / watchdog.state.json — this is
         ops.supervisor's opinion, based only on whether the process it
         started is alive.
      2. ops.diagnostics' offline report (heartbeat freshness, MT5 state
         as last reported by the worker, SQLite integrity, disk, last
         backup) — never requires a live MT5/Telegram session.

    Never prints a credential — ops.diagnostics already guarantees this
    (see test_ops_diagnostics.py), and this script never reads .env itself.
#>
param(
    [string]$RepoRoot,
    [string]$VenvPath,
    [string]$StateDir,
    [switch]$Deep
)

. (Join-Path $PSScriptRoot 'common.ps1')

$RepoRoot = Resolve-RepoRoot -Override $RepoRoot
if (-not $VenvPath) { $VenvPath = Join-Path $RepoRoot '.venv' }
if (-not $StateDir) { $StateDir = Join-Path $RepoRoot 'ops_state' }
$venvPython = Join-Path $VenvPath 'Scripts\python.exe'

Write-Host '--- Supervisor (OS process) ---'
foreach ($target in @('worker', 'watchdog')) {
    $statePath = Join-Path $StateDir "$target.state.json"
    if (-not (Test-Path $statePath)) {
        Write-Status -Status 'NOT_VERIFIED' -Message "$target : sin estado registrado (nunca iniciado aquí con start-$target.ps1)"
        continue
    }
    $state = Get-Content $statePath -Raw | ConvertFrom-Json
    $statusWord = switch ($state.status) {
        'HEALTHY'   { 'OK' }
        'STARTING'  { 'OK' }
        'STOPPED'   { 'OK' }
        'STOPPING'  { 'WARNING' }
        'DEGRADED'  { 'WARNING' }
        'UNHEALTHY' { 'ERROR' }
        default     { 'NOT_VERIFIED' }
    }
    Write-Status -Status $statusWord -Message "$target : $($state.status) (PID=$($state.pid), reinicios_en_ventana=$($state.restarts_in_window), $($state.detail))"
}

Write-Host "`n--- Diagnóstico (ops.diagnostics) ---"
if (-not (Test-Path $venvPython)) {
    Write-Status -Status 'NOT_VERIFIED' -Message "No existe $venvPython; ejecute install.ps1 primero"
    exit 0
}

$diagArgs = @(
    '-m', 'ops.diagnostics',
    '--repo-root', $RepoRoot,
    '--backup-dir', (Join-Path $RepoRoot 'backups'),
    '--logs-dir', (Join-Path $RepoRoot 'logs')
)
if ($Deep) { $diagArgs += '--deep' }
& $venvPython @diagArgs
exit $LASTEXITCODE
