<#
.SYNOPSIS
    Fase 7, section 12 — revert to a previously-known-good ref.

.DESCRIPTION
    Same controlled procedure as update.ps1 (backup -> stop -> checkout ->
    reinstall -> restart), run in reverse. -Ref defaults to the
    'previous_ref' update.ps1 recorded in ops_state\last_update.json, so
    the common case ("undo the last update") needs no argument — but an
    explicit -Ref is always accepted for rolling back further than that.

    Schema safety (section 12: "no asumir que toda migración SQLite es
    reversible"): before restarting anything, this checks the live
    database's SQLite user_version against the rolled-back code's
    SCHEMA_VERSION. If the database was migrated to a newer schema by the
    version being rolled back FROM, the older code cannot safely read it
    — app/repositories/migrations.py already refuses to start against a
    newer schema (IncompatibleSchemaError) rather than corrupting
    anything, but this script checks it *before* restarting so the
    operator sees a clear message instead of a crashed worker. In that
    case it stops short of restarting and recommends restore-sqlite.ps1
    against the backup taken immediately before the update being undone.
#>
param(
    [string]$RepoRoot,
    [string]$VenvPath,
    [string]$Ref,
    [switch]$DryRun
)

. (Join-Path $PSScriptRoot 'common.ps1')

$RepoRoot = Resolve-RepoRoot -Override $RepoRoot
if (-not $VenvPath) { $VenvPath = Join-Path $RepoRoot '.venv' }
$stateDir = Join-Path $RepoRoot 'ops_state'

if (-not $Ref) {
    $lastUpdatePath = Join-Path $stateDir 'last_update.json'
    if (-not (Test-Path $lastUpdatePath)) {
        throw "No se indicó -Ref y no hay $lastUpdatePath (ningún update.ps1 registrado todavía en este checkout)."
    }
    $lastUpdate = Get-Content $lastUpdatePath -Raw | ConvertFrom-Json
    $Ref = $lastUpdate.previous_ref
    Write-Status -Status 'INFO' -Message "Sin -Ref explícito: usando previous_ref registrado por la última actualización: $Ref"
}

$currentRef = Get-CurrentGitRef -RepoRoot $RepoRoot
Write-Status -Status 'INFO' -Message "Ref actual: $currentRef"
Write-Status -Status 'INFO' -Message "Ref de rollback: $Ref"

$workerWasRunning = Test-Path (Join-Path $stateDir 'worker.lock.json')
$watchdogWasRunning = Test-Path (Join-Path $stateDir 'watchdog.lock.json')

if ($DryRun) {
    Write-Status -Status 'OK' -Message 'DryRun: no se realizó ningún cambio.'
    exit 0
}

& (Join-Path $PSScriptRoot 'backup-sqlite.ps1') -RepoRoot $RepoRoot -VenvPath $VenvPath
if ($LASTEXITCODE -ne 0) { throw 'El backup previo al rollback falló; rollback abortado.' }

if ($workerWasRunning) {
    & (Join-Path $PSScriptRoot 'stop-worker.ps1') -Target worker -RepoRoot $RepoRoot
    if ($LASTEXITCODE -ne 0) { throw 'No se pudo detener el worker de forma confirmada; rollback abortado.' }
}
if ($watchdogWasRunning) {
    & (Join-Path $PSScriptRoot 'stop-worker.ps1') -Target watchdog -RepoRoot $RepoRoot
    if ($LASTEXITCODE -ne 0) { throw 'No se pudo detener el watchdog de forma confirmada; rollback abortado.' }
}

$targetSha = Invoke-ControlledCheckout -RepoRoot $RepoRoot -Ref $Ref
Write-Status -Status 'OK' -Message "Checkout de rollback completado: $targetSha"

& (Join-Path $PSScriptRoot 'install.ps1') -RepoRoot $RepoRoot -VenvPath $VenvPath
if ($LASTEXITCODE -ne 0) { throw "La instalación tras el rollback a $targetSha falló." }

# --- Schema compatibility check before restarting anything ---------------
$venvPython = Join-Path $VenvPath 'Scripts\python.exe'
$databasePath = Join-Path $RepoRoot 'data\signals.db'
$checkScript = @'
import sqlite3, sys
from pathlib import Path
from app.repositories.migrations import SCHEMA_VERSION, current_version

db_path = Path(sys.argv[1])
if not db_path.is_file():
    print("NO_DATABASE")
    raise SystemExit(0)
conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
try:
    version = current_version(conn)
finally:
    conn.close()
print(f"{version} {SCHEMA_VERSION}")
'@
$checkOutput = (& $venvPython -c $checkScript $databasePath).Trim()
if ($checkOutput -eq 'NO_DATABASE') {
    Write-Status -Status 'NOT_VERIFIED' -Message 'No existe data\signals.db todavía; nada que comprobar en cuanto a esquema.'
} else {
    $parts = $checkOutput -split ' '
    $dbVersion = [int]$parts[0]
    $codeVersion = [int]$parts[1]
    if ($dbVersion -gt $codeVersion) {
        Write-Status -Status 'ERROR' -Message @"
La base de datos está en schema_version=$dbVersion pero el código de $targetSha solo soporta hasta $codeVersion.
Esta versión NO puede leer la base actual de forma segura; no se reinició ningún proceso.
Restaure el backup tomado justo antes de la actualización que se está revirtiendo con restore-sqlite.ps1
y luego vuelva a ejecutar este rollback.
"@
        exit 2
    }
    Write-Status -Status 'OK' -Message "Compatibilidad de esquema verificada (base=$dbVersion, código=$codeVersion)."
}

if ($workerWasRunning) { & (Join-Path $PSScriptRoot 'start-worker.ps1') -RepoRoot $RepoRoot -VenvPath $VenvPath }
if ($watchdogWasRunning) { & (Join-Path $PSScriptRoot 'start-watchdog.ps1') -RepoRoot $RepoRoot -VenvPath $VenvPath }

Write-Status -Status 'OK' -Message "Rollback completado: $currentRef -> $targetSha"
& (Join-Path $PSScriptRoot 'status.ps1') -RepoRoot $RepoRoot -VenvPath $VenvPath
