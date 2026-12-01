<#
.SYNOPSIS
    Fase 7, section 12 — controlled update to a specific, verified ref.

.DESCRIPTION
    Never 'git pull'. Always: backup SQLite -> stop worker/watchdog ->
    fetch + checkout the exact resolved commit for -Ref (a tag or SHA, not
    a floating branch name) -> reinstall from the lock file -> validate ->
    restart whatever was running before -> report. Refuses to run at all
    on a dirty working tree (Invoke-ControlledCheckout), and records
    previous/new commit in ops_state\last_update.json so rollback.ps1 has
    an exact target without the operator needing to remember one.

.PARAMETER Ref
    Mandatory. A tag or commit SHA to update to — never a branch name, so
    "update to vX" means the same thing every time it is run.

.PARAMETER DryRun
    Prints the plan (current ref, target ref, what would be stopped) and
    exits without changing anything — the safe way to see what a real run
    would do, including against this very checkout.
#>
param(
    [string]$RepoRoot,
    [string]$VenvPath,
    [Parameter(Mandatory)][string]$Ref,
    [switch]$DryRun,
    [switch]$RunFullTests
)

. (Join-Path $PSScriptRoot 'common.ps1')

$RepoRoot = Resolve-RepoRoot -Override $RepoRoot
if (-not $VenvPath) { $VenvPath = Join-Path $RepoRoot '.venv' }
$stateDir = Join-Path $RepoRoot 'ops_state'

$previousRef = Get-CurrentGitRef -RepoRoot $RepoRoot
Write-Status -Status 'INFO' -Message "Ref actual: $previousRef"
Write-Status -Status 'INFO' -Message "Ref objetivo: $Ref"

$workerWasRunning = Test-Path (Join-Path $stateDir 'worker.lock.json')
$watchdogWasRunning = Test-Path (Join-Path $stateDir 'watchdog.lock.json')
Write-Status -Status 'INFO' -Message "Worker en ejecución: $workerWasRunning / Watchdog en ejecución: $watchdogWasRunning"

if ($DryRun) {
    Write-Status -Status 'OK' -Message 'DryRun: no se realizó ningún cambio. Pasos que se ejecutarían: backup -> detener -> checkout -> reinstalar -> validar -> reiniciar.'
    exit 0
}

# --- Step 1: backup first, before touching any running process ---------
& (Join-Path $PSScriptRoot 'backup-sqlite.ps1') -RepoRoot $RepoRoot -VenvPath $VenvPath
if ($LASTEXITCODE -ne 0) { throw 'El backup previo a la actualización falló; actualización abortada.' }

# --- Step 2: ordered stop ------------------------------------------------
if ($workerWasRunning) {
    & (Join-Path $PSScriptRoot 'stop-worker.ps1') -Target worker -RepoRoot $RepoRoot
    if ($LASTEXITCODE -ne 0) { throw 'No se pudo detener el worker de forma confirmada; actualización abortada.' }
}
if ($watchdogWasRunning) {
    & (Join-Path $PSScriptRoot 'stop-worker.ps1') -Target watchdog -RepoRoot $RepoRoot
    if ($LASTEXITCODE -ne 0) { throw 'No se pudo detener el watchdog de forma confirmada; actualización abortada.' }
}

# --- Step 3: controlled checkout (never a bare git pull) -----------------
try {
    $newSha = Invoke-ControlledCheckout -RepoRoot $RepoRoot -Ref $Ref
    Write-Status -Status 'OK' -Message "Checkout controlado completado: $newSha"
} catch {
    Write-Status -Status 'ERROR' -Message "Checkout falló, repositorio dejado en $previousRef si el fetch no llegó a aplicarse: $_"
    throw
}

# --- Step 4: reinstall from the (possibly changed) lock file -------------
& (Join-Path $PSScriptRoot 'install.ps1') -RepoRoot $RepoRoot -VenvPath $VenvPath
if ($LASTEXITCODE -ne 0) {
    Write-Status -Status 'ERROR' -Message "La instalación tras el checkout falló en $newSha. Use rollback.ps1 -Ref $previousRef para revertir."
    throw 'Instalación post-checkout fallida.'
}

# --- Step 5: validations (compileall/pip check already in install.ps1; --
#             pytest/ruff are opt-in since a VPS may not keep requeriments-
#             dev-lock.txt installed in production).
if ($RunFullTests) {
    $venvPython = Join-Path $VenvPath 'Scripts\python.exe'
    Invoke-Checked -FilePath $venvPython -ArgumentList @('-m', 'ruff', 'check', '.') -WorkingDirectory $RepoRoot | Out-Null
    Invoke-Checked -FilePath $venvPython -ArgumentList @('-m', 'pytest', '-q') -WorkingDirectory $RepoRoot | Out-Null
    Write-Status -Status 'OK' -Message 'Ruff y pytest completos aprobados tras la actualización.'
}

# --- Step 6: restart only what was running before -------------------------
if ($workerWasRunning) { & (Join-Path $PSScriptRoot 'start-worker.ps1') -RepoRoot $RepoRoot -VenvPath $VenvPath }
if ($watchdogWasRunning) { & (Join-Path $PSScriptRoot 'start-watchdog.ps1') -RepoRoot $RepoRoot -VenvPath $VenvPath }

# --- Step 7: record for rollback.ps1 --------------------------------------
New-Item -ItemType Directory -Path $stateDir -Force | Out-Null
[pscustomobject]@{
    previous_ref = $previousRef
    new_ref      = $newSha
    updated_at_utc = (Get-Date).ToUniversalTime().ToString('o')
} | ConvertTo-Json | Out-File -FilePath (Join-Path $stateDir 'last_update.json') -Encoding utf8 -Force

Write-Status -Status 'OK' -Message "Actualización completada: $previousRef -> $newSha. Para revertir: rollback.ps1 -Ref $previousRef"
& (Join-Path $PSScriptRoot 'status.ps1') -RepoRoot $RepoRoot -VenvPath $VenvPath
