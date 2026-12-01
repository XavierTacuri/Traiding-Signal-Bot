<#
.SYNOPSIS
    Fase 7, section 9 — restore a backup into a NEW file; never in place.

.DESCRIPTION
    This script never overwrites the live database and never stops any
    process by itself. It restores the chosen backup into a fresh,
    timestamped file under -DestinationDir and prints the exact manual
    steps required to actually use it — section 9 is explicit that
    swapping a restored file into production is a deliberate, separate
    operator action, never an automated side effect of "restore".

    Run this only after an operator has already stopped the worker (see
    stop-worker.ps1) if the intent is to eventually replace the live file;
    this script itself never touches anything but -DestinationDir.
#>
param(
    [string]$RepoRoot,
    [string]$VenvPath,
    [Parameter(Mandatory)][string]$BackupPath,
    [string]$DestinationDir,
    [switch]$SkipVerify
)

. (Join-Path $PSScriptRoot 'common.ps1')

$RepoRoot = Resolve-RepoRoot -Override $RepoRoot
if (-not $VenvPath) { $VenvPath = Join-Path $RepoRoot '.venv' }
if (-not $DestinationDir) { $DestinationDir = Join-Path $RepoRoot 'restore' }
$venvPython = Join-Path $VenvPath 'Scripts\python.exe'

if (-not (Test-Path $venvPython)) { throw "No existe $venvPython. Ejecute install.ps1 primero." }
if (-not (Test-Path $BackupPath)) { throw "No existe el backup indicado: $BackupPath" }

$cliArgs = @('-m', 'ops.sqlite_backup', 'restore', '--backup-path', $BackupPath, '--destination-dir', $DestinationDir)
if ($SkipVerify) { $cliArgs += '--skip-verify' }

& $venvPython @cliArgs
$exitCode = $LASTEXITCODE
if ($exitCode -eq 0) {
    Write-Status -Status 'OK' -Message @"
Restauración completada en un archivo NUEVO dentro de $DestinationDir.
Este archivo NO sustituyó la base en uso. Para usarlo en producción (manual, deliberado):
  1. Confirme que el worker y el watchdog están detenidos (stop-worker.ps1 -Target worker; -Target watchdog).
  2. Verifique esquema/migraciones y señales/outbox del archivo restaurado antes de continuar.
  3. Mueva data\signals.db actual a un lugar seguro (no lo borre).
  4. Copie el archivo restaurado a data\signals.db.
  5. Inicie el worker y confirme con status.ps1 antes de considerar la restauración terminada.
Ningún paso de este script reenvía notificaciones ni marca señales como enviadas de nuevo.
"@
} else {
    Write-Status -Status 'ERROR' -Message 'La restauración falló o el backup no pasó la verificación; no se creó ningún archivo a medio restaurar.'
}
exit $exitCode
