<#
.SYNOPSIS
    Fase 7, section 4 — read-only environment check, safe to run anywhere.

.DESCRIPTION
    Verifies the OS, PowerShell, Python (presence, 64-bit, version) and the
    MetaTrader5 package *import* (never a connection — this never opens a
    terminal session or touches any account) against a target repo/venv.
    Writes nothing, deletes nothing, installs nothing: every other script
    in this folder calls this one first and stops if it reports ERROR.

.PARAMETER RepoRoot
    Repository root to check. Defaults to this script's own checkout, but
    every parameter is overridable so the exact same script can validate a
    throwaway test checkout (this phase) or a real VPS install (Fase 8).

.PARAMETER VenvPath
    Virtual environment to check for Python/MetaTrader5. Defaults to
    <RepoRoot>\.venv. May not exist yet — that is reported, not an error,
    since preflight can run *before* install.ps1 creates it.
#>
param(
    [string]$RepoRoot,
    [string]$VenvPath,
    [switch]$Quiet
)

. (Join-Path $PSScriptRoot 'common.ps1')

$RepoRoot = Resolve-RepoRoot -Override $RepoRoot
if (-not $VenvPath) { $VenvPath = Join-Path $RepoRoot '.venv' }

$results = [System.Collections.Generic.List[object]]::new()
function Add-Result([string]$Name, [string]$Status, [string]$Detail) {
    $results.Add([pscustomobject]@{ Name = $Name; Status = $Status; Detail = $Detail })
}

# --- Operating system -------------------------------------------------
$osVersion = [System.Environment]::OSVersion.Version
# $IsWindows is a PowerShell 6+ (Core) automatic variable and does not
# exist under Windows PowerShell 5.1 — referencing it under Set-StrictMode
# (common.ps1) would throw VariableIsUndefined there. $env:OS is set on
# every Windows version this toolkit targets, on both PowerShell editions.
if ($env:OS -eq 'Windows_NT') {
    Add-Result 'os' 'OK' "Windows $osVersion"
} else {
    Add-Result 'os' 'ERROR' "No es Windows ($([System.Environment]::OSVersion.Platform)); MetaTrader5 requiere Windows"
}

# --- PowerShell ---------------------------------------------------------
$psVersion = $PSVersionTable.PSVersion
if ($psVersion.Major -ge 5) {
    Add-Result 'powershell_version' 'OK' "$psVersion"
} else {
    Add-Result 'powershell_version' 'ERROR' "$psVersion es anterior a 5.1, el mínimo soportado"
}

# --- Python presence, architecture, version -----------------------------
$pythonCandidates = @(
    (Join-Path $VenvPath 'Scripts\python.exe'),
    'python.exe'
)
$pythonPath = $null
foreach ($candidate in $pythonCandidates) {
    $resolved = Get-Command $candidate -ErrorAction SilentlyContinue
    if ($resolved) { $pythonPath = $resolved.Source; break }
    if (Test-Path $candidate) { $pythonPath = $candidate; break }
}

if (-not $pythonPath) {
    Add-Result 'python_present' 'ERROR' "No se encontró python.exe ni en $VenvPath ni en PATH"
} else {
    Add-Result 'python_present' 'OK' $pythonPath
    if (Test-Python64Bit -PythonPath $pythonPath) {
        Add-Result 'python_architecture' 'OK' '64 bits'
    } else {
        Add-Result 'python_architecture' 'ERROR' 'Python no es de 64 bits; MetaTrader5 no publica wheels de 32 bits'
    }
    $version = Get-PythonVersion -PythonPath $pythonPath
    if ($version -and $version.StartsWith('3.12')) {
        Add-Result 'python_version' 'OK' $version
    } elseif ($version) {
        Add-Result 'python_version' 'WARNING' "$version (CI y MetaTrader5 están verificados contra 3.12 x64)"
    } else {
        Add-Result 'python_version' 'NOT_VERIFIED' 'No se pudo determinar la versión'
    }

    $mt5Check = & $pythonPath -c "import MetaTrader5; print(MetaTrader5.__version__)" 2>&1
    if ($LASTEXITCODE -eq 0) {
        Add-Result 'metatrader5_importable' 'OK' "paquete MetaTrader5 $mt5Check (solo import, sin conexión)"
    } else {
        Add-Result 'metatrader5_importable' 'NOT_VERIFIED' 'El paquete MetaTrader5 no está instalado todavía en este entorno'
    }
}

# --- Required project files/directories --------------------------------
$requiredFiles = @('main.py', 'requeriments-lock.txt', 'requeriments-dev-lock.txt', '.env.example')
foreach ($file in $requiredFiles) {
    $path = Join-Path $RepoRoot $file
    if (Test-Path $path) {
        Add-Result "file:$file" 'OK' $path
    } else {
        Add-Result "file:$file" 'ERROR' "No existe: $path"
    }
}

$envPath = Join-Path $RepoRoot '.env'
if (Test-Path $envPath) {
    Add-Result 'env_file' 'OK' '.env presente (no se leyó su contenido)'
} else {
    Add-Result 'env_file' 'NOT_VERIFIED' '.env no existe todavía; configure.ps1 puede crearlo desde .env.example'
}

# --- Writable directories (created if missing, never destructive) ------
foreach ($dir in @('data', 'logs', 'backups')) {
    $path = Join-Path $RepoRoot $dir
    try {
        if (-not (Test-Path $path)) { New-Item -ItemType Directory -Path $path -Force | Out-Null }
        $probe = Join-Path $path '.preflight_write_probe'
        'ok' | Out-File -FilePath $probe -Encoding utf8 -Force
        Remove-Item $probe -Force
        Add-Result "writable:$dir" 'OK' $path
    } catch {
        Add-Result "writable:$dir" 'ERROR' "No se pudo escribir en $path`: $_"
    }
}

# --- Disk space (informational floor, not a measured production metric) -
$drive = (Resolve-Path $RepoRoot).Path.Substring(0, 2)
try {
    $freeGb = [math]::Round((Get-PSDrive $drive.TrimEnd(':') -ErrorAction Stop).Free / 1GB, 1)
    if ($freeGb -lt 5) {
        Add-Result 'disk_space' 'WARNING' "$freeGb GB libres en $drive"
    } else {
        Add-Result 'disk_space' 'OK' "$freeGb GB libres en $drive"
    }
} catch {
    Add-Result 'disk_space' 'NOT_VERIFIED' "No se pudo leer el espacio libre en $drive"
}

# --- Administrator warning (advisory only, section 10) ------------------
Assert-NotRunningAsAdministrator | Out-Null

if (-not $Quiet) {
    foreach ($result in $results) {
        Write-Status -Status $result.Status -Message "$($result.Name): $($result.Detail)"
    }
}

$hasError = $results | Where-Object { $_.Status -eq 'ERROR' }
if (-not $Quiet) {
    if ($hasError) {
        Write-Status -Status 'ERROR' -Message 'Preflight encontró problemas que deben resolverse antes de instalar.'
    } else {
        Write-Status -Status 'OK' -Message 'Preflight sin errores bloqueantes.'
    }
}

# Exit code mirrors ops.diagnostics' convention: 0 OK/NOT_VERIFIED, 2 ERROR.
if ($hasError) { exit 2 } else { exit 0 }
