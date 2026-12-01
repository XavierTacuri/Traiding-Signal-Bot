<#
.SYNOPSIS
    Fase 7, section 8 — create a verified SQLite backup via the Online
    Backup API (ops.sqlite_backup, never a raw file copy).

.DESCRIPTION
    Thin wrapper: all the actual logic (Online Backup API, integrity
    check, atomic rename, retention pruning) lives in ops/sqlite_backup.py,
    which is unit-tested directly (test/test_ops_sqlite_backup.py). This
    script only resolves paths and calls it — consistent with every other
    script in this folder never reimplementing what ops/ already does.

.PARAMETER Keep
    Retention count (section 8: "retención configurable"). Older backups
    beyond this count are pruned, and only after the new one passes its
    own integrity check — a failed backup never touches the ones before it.
#>
param(
    [string]$RepoRoot,
    [string]$VenvPath,
    [string]$DatabasePath,
    [string]$BackupDir,
    [int]$Keep = 14
)

. (Join-Path $PSScriptRoot 'common.ps1')

$RepoRoot = Resolve-RepoRoot -Override $RepoRoot
if (-not $VenvPath) { $VenvPath = Join-Path $RepoRoot '.venv' }
if (-not $DatabasePath) { $DatabasePath = Join-Path $RepoRoot 'data\signals.db' }
if (-not $BackupDir) { $BackupDir = Join-Path $RepoRoot 'backups' }
$venvPython = Join-Path $VenvPath 'Scripts\python.exe'

if (-not (Test-Path $venvPython)) { throw "No existe $venvPython. Ejecute install.ps1 primero." }
if (-not (Test-Path $DatabasePath)) {
    Write-Status -Status 'NOT_VERIFIED' -Message "No existe $DatabasePath todavía (el worker nunca escribió aquí); nada que respaldar."
    exit 0
}

& $venvPython -m ops.sqlite_backup backup --source $DatabasePath --backup-dir $BackupDir --keep $Keep
$exitCode = $LASTEXITCODE
if ($exitCode -eq 0) {
    Write-Status -Status 'OK' -Message "Backup completado en $BackupDir"
} else {
    Write-Status -Status 'ERROR' -Message 'El backup falló; ver salida de ops.sqlite_backup arriba. El backup anterior (si existe) no fue tocado.'
}
exit $exitCode
