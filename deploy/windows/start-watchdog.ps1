<#
.SYNOPSIS
    Fase 7, sections 5-7 — start the Fase 5 watchdog under ops.supervisor.

.DESCRIPTION
    Mirrors start-worker.ps1 exactly, but for 'python -m app.monitoring.
    watchdog' (unchanged Fase 5 code) via 'ops.supervisor --name watchdog'.
    A SEPARATE lock/state name ('watchdog', never 'worker') — section 6:
    "no tratar MT5 y watchdog como procesos idénticos" — so starting,
    stopping or restarting one never touches the other's lock or state.
#>
param(
    [string]$RepoRoot,
    [string]$VenvPath,
    [string]$StateDir,
    [int]$MaxRestarts = 5,
    [int]$StartupWaitSeconds = 3,
    # Advanced/testing only — see start-worker.ps1's identical parameter.
    [string]$CommandOverrideJson
)

. (Join-Path $PSScriptRoot 'common.ps1')

$RepoRoot = Resolve-RepoRoot -Override $RepoRoot
if (-not $VenvPath) { $VenvPath = Join-Path $RepoRoot '.venv' }
if (-not $StateDir) { $StateDir = Join-Path $RepoRoot 'ops_state' }
$venvPython = Join-Path $VenvPath 'Scripts\python.exe'
if (-not (Test-Path $venvPython)) {
    throw "No existe $venvPython. Ejecute install.ps1 primero."
}

New-Item -ItemType Directory -Path $StateDir -Force | Out-Null
$logDir = Join-Path $RepoRoot 'logs'
New-Item -ItemType Directory -Path $logDir -Force | Out-Null
$outLogPath = Join-Path $logDir 'supervisor-watchdog.out.log'
$errLogPath = Join-Path $logDir 'supervisor-watchdog.err.log'

$supervisorArgs = @('-m', 'ops.supervisor', '--name', 'watchdog', '--state-dir', $StateDir, '--max-restarts', $MaxRestarts)
if ($CommandOverrideJson) { $supervisorArgs += '--command-json'; $supervisorArgs += $CommandOverrideJson }

# Start-Process refuses identical paths for stdout/stderr redirection, so
# these are two distinct files, combined only when reporting a failure below.
# -ArgumentList gets ONE pre-quoted string (ConvertTo-ArgumentString), not
# the raw array — see that helper's docstring in common.ps1 for why.
$process = Start-Process -FilePath $venvPython `
    -ArgumentList (ConvertTo-ArgumentString $supervisorArgs) `
    -WorkingDirectory $RepoRoot `
    -RedirectStandardOutput $outLogPath -RedirectStandardError $errLogPath `
    -WindowStyle Hidden -PassThru

Start-Sleep -Seconds $StartupWaitSeconds

if ($process.HasExited) {
    $tail = @()
    foreach ($path in @($outLogPath, $errLogPath)) {
        if (Test-Path $path) { $tail += Get-Content $path -Tail 10 }
    }
    if ($process.ExitCode -eq 1 -and ($tail -match 'ya está en uso')) {
        Write-Status -Status 'OK' -Message 'El watchdog ya estaba en ejecución (lock existente); no se inició una segunda instancia.'
        exit 0
    }
    Write-Status -Status 'ERROR' -Message "El supervisor del watchdog terminó inmediatamente (exit $($process.ExitCode)). Últimas líneas:`n$($tail -join [Environment]::NewLine)"
    exit 1
}

Write-Status -Status 'OK' -Message "Watchdog iniciado bajo supervisión (PID del supervisor: $($process.Id)). Use status.ps1 para el estado detallado."
exit 0
