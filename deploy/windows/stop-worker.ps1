<#
.SYNOPSIS
    Fase 7, section 6 — request an ordered stop of the worker or watchdog.

.DESCRIPTION
    Writes the stop sentinel file ops.supervisor.Supervisor already checks
    on every poll (<StateDir>\<Target>.stop) and waits for its state file
    to report STOPPED. This is the one script covering both processes
    (-Target worker|watchdog) rather than a near-duplicate stop-watchdog.ps1
    (section 3: "no crear scripts innecesarios si pueden consolidarse").

    Never calls taskkill and never searches for a process by name: the
    only PID this script could ever act on is the one recorded in
    <Target>.lock.json — the exact supervisor process this project started
    — and even that is a last resort after WaitSeconds elapses without the
    supervisor's own graceful shutdown (its own internal grace period,
    separate from and normally shorter than this script's timeout) having
    already finished the job (section 6: "no matar procesos ajenos al
    proyecto" / "no utilizar taskkill indiscriminadamente").
#>
param(
    [ValidateSet('worker', 'watchdog')]
    [string]$Target = 'worker',
    [string]$RepoRoot,
    [string]$StateDir,
    [int]$WaitSeconds = 60
)

. (Join-Path $PSScriptRoot 'common.ps1')

$RepoRoot = Resolve-RepoRoot -Override $RepoRoot
if (-not $StateDir) { $StateDir = Join-Path $RepoRoot 'ops_state' }
$stopSentinel = Join-Path $StateDir "$Target.stop"
$statePath = Join-Path $StateDir "$Target.state.json"
$lockPath = Join-Path $StateDir "$Target.lock.json"

if (-not (Test-Path $lockPath)) {
    Write-Status -Status 'OK' -Message "No hay lock para '$Target'; no hay nada en ejecución que detener."
    exit 0
}

New-Item -ItemType Directory -Path $StateDir -Force | Out-Null
New-Item -ItemType File -Path $stopSentinel -Force | Out-Null
Write-Status -Status 'INFO' -Message "Apagado ordenado solicitado para '$Target' (sentinel: $stopSentinel)"

$deadline = (Get-Date).AddSeconds($WaitSeconds)
while ((Get-Date) -lt $deadline) {
    if (-not (Test-Path $lockPath)) {
        Write-Status -Status 'OK' -Message "'$Target' se detuvo de forma ordenada."
        exit 0
    }
    if (Test-Path $statePath) {
        $state = Get-Content $statePath -Raw | ConvertFrom-Json
        if ($state.status -eq 'STOPPED') {
            Write-Status -Status 'OK' -Message "'$Target' reportó STOPPED."
            exit 0
        }
    }
    Start-Sleep -Seconds 1
}

# Last resort: the supervisor's own graceful-shutdown path did not finish
# in time. Act only on the exact PID this project recorded, never a
# system-wide search.
Write-Status -Status 'WARNING' -Message "'$Target' no confirmó el apagado en ${WaitSeconds}s; intentando detener el PID exacto registrado."
try {
    $lock = Get-Content $lockPath -Raw | ConvertFrom-Json
    $proc = Get-Process -Id $lock.pid -ErrorAction SilentlyContinue
    if ($proc) {
        Stop-Process -Id $lock.pid -Force
        Write-Status -Status 'WARNING' -Message "Supervisor de '$Target' (PID $($lock.pid)) detenido a la fuerza. Revise logs antes de reiniciar: el hijo pudo quedar sin apagado ordenado."
    }
} catch {
    Write-Status -Status 'ERROR' -Message "No se pudo confirmar ni forzar el apagado de '$Target': $_"
    exit 1
}
Remove-Item $lockPath -Force -ErrorAction SilentlyContinue
Remove-Item $stopSentinel -Force -ErrorAction SilentlyContinue
exit 1
