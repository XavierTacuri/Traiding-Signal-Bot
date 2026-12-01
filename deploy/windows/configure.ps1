<#
.SYNOPSIS
    Fase 7, section 11 — create/validate .env without ever overwriting it
    or printing a secret.

.DESCRIPTION
    If .env does not exist, copies .env.example to .env (the operator must
    then fill in real values by hand — this script never asks for or
    writes a credential). If .env already exists, it is left completely
    untouched; this only reports which variable *names* from .env.example
    are missing from it, never their values (section 11: "los errores no
    deben mostrar secretos").
#>
param(
    [string]$RepoRoot
)

. (Join-Path $PSScriptRoot 'common.ps1')

$RepoRoot = Resolve-RepoRoot -Override $RepoRoot
$envPath = Join-Path $RepoRoot '.env'
$examplePath = Join-Path $RepoRoot '.env.example'

if (-not (Test-Path $examplePath)) {
    throw "No existe $examplePath; no se puede generar .env"
}

if (-not (Test-Path $envPath)) {
    Copy-Item $examplePath $envPath
    Write-Status -Status 'OK' -Message ".env creado a partir de .env.example en $envPath. Complete los valores reales (Telegram, rutas) antes de iniciar el worker."
    exit 0
}

Write-Status -Status 'OK' -Message ".env ya existe en $envPath; no se modifica (sección 4/11: nunca sobrescribir una configuración existente)."

# Compare variable *names* only (never values) so a missing setting is
# caught without ever reading or printing what is already configured.
function Get-VariableNames([string]$Path) {
    (Get-Content $Path) |
        Where-Object { $_ -match '^[A-Z][A-Z0-9_]*=' } |
        ForEach-Object { ($_ -split '=', 2)[0] }
}

$expected = Get-VariableNames $examplePath
$present = Get-VariableNames $envPath
$missing = $expected | Where-Object { $_ -notin $present }

if ($missing) {
    Write-Status -Status 'WARNING' -Message "Variables presentes en .env.example pero ausentes de .env: $($missing -join ', ')"
    exit 1
} else {
    Write-Status -Status 'OK' -Message 'Todas las variables de .env.example están presentes en .env (no se validaron sus valores).'
    exit 0
}
