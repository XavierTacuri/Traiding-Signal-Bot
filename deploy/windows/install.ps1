<#
.SYNOPSIS
    Fase 7, section 4 — idempotent, reproducible local installation.

.DESCRIPTION
    Creates a dedicated virtual environment (only if one does not already
    exist at -VenvPath), installs from the locked requirements file, runs
    'pip check', verifies required directories are writable, and runs a
    minimal offline smoke test (imports app.core.config and backtesting —
    never MetaTrader5, never a real .env). Running it twice in a row is a
    no-op the second time: pip install against an already-satisfied lock
    file does nothing, and an existing venv is reused, never recreated,
    unless -Recreate is passed explicitly (section 4: "no copiar entornos
    virtuales entre máquinas" — this always builds one locally from the
    lock file, never copies one in from elsewhere).

.PARAMETER Dev
    Install requeriments-dev-lock.txt (pytest/ruff/pip-audit included)
    instead of the production-only requeriments-lock.txt. Use for a VPS
    that will also run diagnostics/tests locally; omit for a minimal
    production-only install.

.PARAMETER Recreate
    Delete and rebuild the venv even if one already exists. Off by default
    — install.ps1 must be safe to re-run without operator intervention.
#>
param(
    [string]$RepoRoot,
    [string]$VenvPath,
    [switch]$Dev,
    [switch]$Recreate,
    [switch]$SkipSmokeTest
)

. (Join-Path $PSScriptRoot 'common.ps1')

$RepoRoot = Resolve-RepoRoot -Override $RepoRoot
if (-not $VenvPath) { $VenvPath = Join-Path $RepoRoot '.venv' }

Write-Status -Status 'INFO' -Message "Instalando en $RepoRoot (venv: $VenvPath)"

# --- Step 1: preflight must pass before touching anything --------------
$preflightScript = Join-Path $PSScriptRoot 'preflight.ps1'
& $preflightScript -RepoRoot $RepoRoot -VenvPath $VenvPath -Quiet
if ($LASTEXITCODE -eq 2) {
    throw "Preflight reportó errores bloqueantes. Ejecute preflight.ps1 (sin -Quiet) para el detalle y resuélvalos antes de instalar."
}

# --- Step 2: virtual environment (idempotent) ---------------------------
$venvPython = Join-Path $VenvPath 'Scripts\python.exe'
if ($Recreate -and (Test-Path $VenvPath)) {
    Write-Status -Status 'INFO' -Message "Eliminando venv existente en $VenvPath (-Recreate)"
    Remove-Item -Recurse -Force $VenvPath
}
if (-not (Test-Path $venvPython)) {
    $basePython = (Get-Command 'py' -ErrorAction SilentlyContinue)
    if ($basePython) {
        Write-Status -Status 'INFO' -Message 'Creando entorno virtual con "py -3.12"'
        Invoke-Checked -FilePath 'py' -ArgumentList @('-3.12', '-m', 'venv', $VenvPath) | Out-Null
    } else {
        Write-Status -Status 'INFO' -Message 'Creando entorno virtual con "python"'
        Invoke-Checked -FilePath 'python' -ArgumentList @('-m', 'venv', $VenvPath) | Out-Null
    }
    Write-Status -Status 'OK' -Message "Entorno virtual creado en $VenvPath"
} else {
    Write-Status -Status 'OK' -Message "Reutilizando entorno virtual existente en $VenvPath (no se copió de otra máquina)"
}

# --- Step 3: install from the locked requirements file only -------------
$lockFile = Join-Path $RepoRoot $(if ($Dev) { 'requeriments-dev-lock.txt' } else { 'requeriments-lock.txt' })
if (-not (Test-Path $lockFile)) {
    throw "No existe el archivo lock esperado: $lockFile"
}
Write-Status -Status 'INFO' -Message "Instalando dependencias desde $lockFile (nunca paquetes sueltos sin fijar)"
Invoke-Checked -FilePath $venvPython -ArgumentList @('-m', 'pip', 'install', '--upgrade', 'pip') | Out-Null
Invoke-Checked -FilePath $venvPython -ArgumentList @('-m', 'pip', 'install', '-r', $lockFile) | Out-Null
Write-Status -Status 'OK' -Message 'Dependencias instaladas'

# --- Step 4: pip check ----------------------------------------------------
try {
    Invoke-Checked -FilePath $venvPython -ArgumentList @('-m', 'pip', 'check') | Out-Null
    Write-Status -Status 'OK' -Message 'pip check: sin requisitos rotos'
} catch {
    throw "pip check falló tras la instalación: $_"
}

# --- Step 5: required directories, never inside a folder update.ps1 replaces
foreach ($dir in @('data', 'logs', 'backups', 'ops_state')) {
    $path = Join-Path $RepoRoot $dir
    New-Item -ItemType Directory -Path $path -Force | Out-Null
    Write-Status -Status 'OK' -Message "Directorio operativo listo: $path"
}

# --- Step 6: never overwrite an existing .env ----------------------------
$envPath = Join-Path $RepoRoot '.env'
$envExamplePath = Join-Path $RepoRoot '.env.example'
if (Test-Path $envPath) {
    Write-Status -Status 'OK' -Message '.env ya existe; no se sobrescribió (sección 4/11)'
} else {
    Write-Status -Status 'WARNING' -Message ".env no existe. Ejecute configure.ps1 para crearlo a partir de $envExamplePath y complételo manualmente — install.ps1 nunca escribe credenciales."
}

# --- Step 7: offline smoke test (no MT5, no Telegram, no real .env) -----
if (-not $SkipSmokeTest) {
    $smokeTestCode = @'
import app.core.config  # noqa: F401 - import-only smoke check
import backtesting.backtesting  # noqa: F401 - import-only smoke check
import ops.supervisor  # noqa: F401
import ops.sqlite_backup  # noqa: F401
import ops.diagnostics  # noqa: F401
print("smoke-ok")
'@
    $result = & $venvPython -c $smokeTestCode 2>&1
    if ($LASTEXITCODE -ne 0 -or $result -notmatch 'smoke-ok') {
        throw "El smoke test offline falló:`n$result"
    }
    Write-Status -Status 'OK' -Message 'Smoke test offline (imports) correcto'
}

Write-Status -Status 'OK' -Message 'Instalación completa. Revise .env y luego use status.ps1 / start-worker.ps1 (section 4/5).'
