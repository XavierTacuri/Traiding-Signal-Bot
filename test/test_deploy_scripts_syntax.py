"""Fase 7, section 14: static validation of every deploy/windows/*.ps1 file.

Uses PowerShell's own parser (System.Management.Automation.Language.Parser)
through a subprocess — no admin rights, no Pester dependency (the repo's
lock files only pin Python packages; adding a PowerShell test framework
would be a second, unrelated dependency surface for one phase). This
catches real syntax errors (unmatched braces, bad parameter blocks) in
every script without executing any of them.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

DEPLOY_DIR = Path(__file__).resolve().parents[1] / "deploy" / "windows"


def _ps1_files() -> list[Path]:
    return sorted(DEPLOY_DIR.rglob("*.ps1"))


@pytest.mark.parametrize("script", _ps1_files(), ids=lambda p: str(p.relative_to(DEPLOY_DIR)))
def test_powershell_script_has_no_syntax_errors(script: Path):
    # Parser.ParseFile returns parse errors as an out-parameter; printing
    # their Count is enough to assert on from the PowerShell side without
    # needing to round-trip structured data back to Python.
    check_command = (
        "$errors = $null; "
        f"[System.Management.Automation.Language.Parser]::ParseFile('{script}', [ref]$null, [ref]$errors) | Out-Null; "
        "if ($errors.Count -gt 0) { $errors | ForEach-Object { Write-Output $_.ToString() }; exit 1 } else { exit 0 }"
    )
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", check_command],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, f"Errores de sintaxis en {script}:\n{result.stdout}\n{result.stderr}"


def test_at_least_the_expected_scripts_are_present():
    names = {p.name for p in _ps1_files()}
    expected = {
        "common.ps1", "preflight.ps1", "install.ps1", "configure.ps1",
        "start-worker.ps1", "start-watchdog.ps1", "stop-worker.ps1", "status.ps1",
        "backup-sqlite.ps1", "restore-sqlite.ps1", "update.ps1", "rollback.ps1",
    }
    assert expected.issubset(names), f"Faltan scripts esperados: {expected - names}"
