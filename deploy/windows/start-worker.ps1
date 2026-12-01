<#
.SYNOPSIS
    Fase 7, sections 5-6 — start the worker under ops.supervisor, detached.

.DESCRIPTION
    Launches 'python -m ops.supervisor --name worker' as a background
    process and returns once it has either (a) stayed up past the short
    startup window, or (b) exited immediately — most commonly because
    ops.process_lock found another instance already running, which this
    script treats as success (the worker IS running), not a failure.

    This is the script a Task Scheduler "At startup"/"At log on" action
    would point at (see task-scheduler/README.md for why interactive-session
    MT5 access makes that distinction matter) — but THIS PHASE NEVER
    REGISTERS that task; it only prepares the script.

.PARAMETER RepoRoot
    Repository root. The worker's own working directory is always this
    value (main.py resolves 'logs/', 'data/' etc. relative to its CWD).

.PARAMETER StateDir
    Where ops.supervisor keeps its lock/state files. Defaults to
    <RepoRoot>\ops_state — must be the SAME value every time this bot
    instance is started/stopped/checked, or the lock becomes meaningless.
#>
param(
    [string]$RepoRoot,
    [string]$VenvPath,
    [string]$StateDir,
    [int]$MaxRestarts = 5,
    [int]$StartupWaitSeconds = 3,
    # Advanced/testing only: overrides the real 'python main.py' target.
    # Never used by this script on its own — only when explicitly passed.
    # A single JSON array string (ops.supervisor's --command-json), e.g.
    # '["python","-c","pass"]" — not a [string[]], because a bare value
    # starting with '-' (like Python's own '-c') passed through
    # 'powershell.exe -File' gets misread as another parameter switch.
    # See test/test_deploy_scripts_functional.py for how this lets
    # start-worker.ps1 itself be tested without ever touching MetaTrader5.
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
$outLogPath = Join-Path $logDir 'supervisor-worker.out.log'
$errLogPath = Join-Path $logDir 'supervisor-worker.err.log'

$supervisorArgs = @('-m', 'ops.supervisor', '--name', 'worker', '--state-dir', $StateDir, '--max-restarts', $MaxRestarts)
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
        Write-Status -Status 'OK' -Message 'El worker ya estaba en ejecución (lock existente); no se inició una segunda instancia.'
        exit 0
    }
    Write-Status -Status 'ERROR' -Message "El supervisor del worker terminó inmediatamente (exit $($process.ExitCode)). Últimas líneas:`n$($tail -join [Environment]::NewLine)"
    exit 1
}

Write-Status -Status 'OK' -Message "Worker iniciado bajo supervisión (PID del supervisor: $($process.Id)). Use status.ps1 para el estado detallado."
exit 0
