<#
.SYNOPSIS
    Fase 7 — shared helpers dot-sourced by every script in deploy/windows/.

.DESCRIPTION
    Nothing in this file performs an action on its own: it only defines
    functions (status reporting, path resolution, a safe command runner).
    Every script that dot-sources this file accepts a -RepoRoot parameter
    so none of them ever assume "the repository I live in" is the one to
    operate on — the same scripts must work unchanged against a throwaway
    test checkout (this phase) and the real deployment later (Fase 8),
    per section 3: "no almacenar datos operativos dentro de carpetas que
    se reemplazarán durante actualizaciones" / "usar rutas configurables".
#>

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Write-Status {
    <#
    .SYNOPSIS
        Prints one line in the same OK/WARNING/ERROR/NOT_VERIFIED vocabulary
        as ops.diagnostics (section 13), so a human reading either output
        learns the same four words instead of two different ad-hoc scales.
    #>
    param(
        [Parameter(Mandatory)][ValidateSet('OK', 'WARNING', 'ERROR', 'NOT_VERIFIED', 'INFO')]
        [string]$Status,
        [Parameter(Mandatory)][string]$Message
    )
    $color = switch ($Status) {
        'OK'           { 'Green' }
        'WARNING'      { 'Yellow' }
        'ERROR'        { 'Red' }
        'NOT_VERIFIED' { 'DarkYellow' }
        default        { 'Gray' }
    }
    Write-Host ("{0,-13} {1}" -f $Status, $Message) -ForegroundColor $color
}

function Resolve-RepoRoot {
    <#
    .SYNOPSIS
        The repository root is always "two levels up from this file"
        (deploy/windows/common.ps1 -> deploy/windows -> deploy -> root)
        unless the caller explicitly overrides it — the override is what
        lets tests point every script at a throwaway checkout instead of
        the real one (section 14: never touch the real machine from a test).
    #>
    param([string]$Override)
    if ($Override) { return (Resolve-Path $Override).Path }
    return (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
}

function Test-Python64Bit {
    <#
    .SYNOPSIS
        True only for a 64-bit CPython — MetaTrader5's wheel is 64-bit only
        (section 2: "Python de 64 bits"), so a 32-bit interpreter must be
        rejected during preflight/install, not discovered later as a cryptic
        pip install failure.
    #>
    param([Parameter(Mandatory)][string]$PythonPath)
    $output = & $PythonPath -c "import struct; print(struct.calcsize('P') * 8)" 2>$null
    return ($LASTEXITCODE -eq 0) -and ($output.Trim() -eq '64')
}

function Get-PythonVersion {
    param([Parameter(Mandatory)][string]$PythonPath)
    $output = & $PythonPath -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')" 2>$null
    if ($LASTEXITCODE -ne 0) { return $null }
    return $output.Trim()
}

function Invoke-Checked {
    <#
    .SYNOPSIS
        Runs an external command and throws with its captured output on a
        non-zero exit code, instead of silently continuing — every script
        here must fail loudly rather than proceed past a broken step
        (section 4: "si falta un requisito, informar claramente").
    #>
    param(
        [Parameter(Mandatory)][string]$FilePath,
        [Parameter(Mandatory)][string[]]$ArgumentList,
        [string]$WorkingDirectory = $PWD
    )
    $output = & $FilePath @ArgumentList 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw "Falló '$FilePath $($ArgumentList -join ' ')' (exit $LASTEXITCODE):`n$output"
    }
    return $output
}

function Assert-NotRunningAsAdministrator {
    <#
    .SYNOPSIS
        Section 5/10: "no utilizar cuentas administrativas para ejecutar
        normalmente el bot" / "no modificar la configuración de seguridad
        real del equipo del propietario". This is advisory only — it warns,
        it never blocks, since an operator may have a legitimate one-off
        reason (installing a Python version machine-wide, say) to run a
        setup step elevated.
    #>
    $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object System.Security.Principal.WindowsPrincipal($identity)
    $isAdmin = $principal.IsInRole([System.Security.Principal.WindowsBuiltInRole]::Administrator)
    if ($isAdmin) {
        Write-Status -Status 'WARNING' -Message `
            "Ejecutando como Administrador. El bot no necesita privilegios de administrador para operar; use una cuenta estándar dedicada en el VPS (sección 10)."
    }
    return $isAdmin
}

function ConvertTo-Win32QuotedArgument {
    <#
    .SYNOPSIS
        Quotes one argument per the Win32/CommandLineToArgvW convention
        (the one python.exe and almost every other native EXE parses with).

    .DESCRIPTION
        Start-Process -ArgumentList does NOT reliably quote array elements
        containing spaces before building the child process's command
        line in Windows PowerShell 5.1 — an element like 'import time;
        time.sleep(30)' can arrive at the child split into several separate
        argv entries instead of one. Every script here that calls
        Start-Process therefore builds ONE already-quoted string via this
        helper (ConvertTo-ArgumentString) and passes that single string to
        -ArgumentList, instead of handing it the raw array.
    #>
    param([Parameter(Mandatory)][AllowEmptyString()][string]$Value)
    if ($Value -eq '') { return '""' }
    if ($Value -notmatch '[\s"]') { return $Value }
    $builder = [System.Text.StringBuilder]::new()
    [void]$builder.Append('"')
    $backslashes = 0
    foreach ($char in $Value.ToCharArray()) {
        if ($char -eq '\') {
            $backslashes++
            continue
        }
        if ($char -eq '"') {
            [void]$builder.Append('\' * ($backslashes * 2 + 1))
            [void]$builder.Append('"')
            $backslashes = 0
            continue
        }
        if ($backslashes -gt 0) {
            [void]$builder.Append('\' * $backslashes)
            $backslashes = 0
        }
        [void]$builder.Append($char)
    }
    if ($backslashes -gt 0) { [void]$builder.Append('\' * ($backslashes * 2)) }
    [void]$builder.Append('"')
    return $builder.ToString()
}

function ConvertTo-ArgumentString {
    param([Parameter(Mandatory)][string[]]$Arguments)
    return ($Arguments | ForEach-Object { ConvertTo-Win32QuotedArgument ([string]$_) }) -join ' '
}

function Get-CurrentGitRef {
    <#
    .SYNOPSIS
        The exact commit currently checked out — used by update.ps1 to
        record "what we were on" before switching, so rollback.ps1 has a
        precise target without the operator needing to remember it.
    #>
    param([Parameter(Mandatory)][string]$RepoRoot)
    return (Invoke-Checked -FilePath 'git' -ArgumentList @('-C', $RepoRoot, 'rev-parse', 'HEAD')).Trim()
}

function Test-GitWorkingTreeClean {
    <#
    .SYNOPSIS
        True only if there is nothing to lose. update.ps1/rollback.ps1 both
        refuse to switch commits on a dirty tree rather than silently
        discard whatever an operator was in the middle of (the harness-wide
        rule this project also follows: never run a destructive git
        operation without checking status first).
    #>
    param([Parameter(Mandatory)][string]$RepoRoot)
    $status = Invoke-Checked -FilePath 'git' -ArgumentList @('-C', $RepoRoot, 'status', '--porcelain')
    return [string]::IsNullOrWhiteSpace(($status | Out-String))
}

function Invoke-ControlledCheckout {
    <#
    .SYNOPSIS
        The one place that ever calls 'git checkout' against a deployment
        checkout (section 12: "nunca ejecutar git pull directamente sobre
        una instalación activa sin un procedimiento de actualización
        controlado"). Always fetches the exact ref first and checks out the
        fetched commit by its resolved SHA — never a floating branch name —
        so "update to vX" is reproducible and auditable after the fact.
    #>
    param(
        [Parameter(Mandatory)][string]$RepoRoot,
        [Parameter(Mandatory)][string]$Ref
    )
    if (-not (Test-GitWorkingTreeClean -RepoRoot $RepoRoot)) {
        throw "El árbol de trabajo en $RepoRoot tiene cambios sin confirmar. Resuélvalos (commit/stash) antes de actualizar; no se descarta nada automáticamente."
    }
    Invoke-Checked -FilePath 'git' -ArgumentList @('-C', $RepoRoot, 'fetch', 'origin', $Ref) | Out-Null
    $targetSha = (Invoke-Checked -FilePath 'git' -ArgumentList @('-C', $RepoRoot, 'rev-parse', 'FETCH_HEAD')).Trim()
    Invoke-Checked -FilePath 'git' -ArgumentList @('-C', $RepoRoot, '-c', 'advice.detachedHead=false', 'checkout', $targetSha) | Out-Null
    return $targetSha
}
