"""PR #12: static regression tests for deploy/linux/trading-watchdog.service.template.

Mirrors test_deploy_linux_scripts.py's style for the worker's template.
These are deliberately text-level checks (never installs or starts the
unit) — the goal is to make the Contabo incident's root cause (the
watchdog running under Wine, with no systemd-level liveness check) fail
CI if it is ever reintroduced, not to validate systemd itself.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DEPLOY_DIR = REPO_ROOT / "deploy" / "linux"
TEMPLATE_PATH = DEPLOY_DIR / "trading-watchdog.service.template"
TEMPLATE_TEXT = TEMPLATE_PATH.read_text(encoding="utf-8")
BASH = shutil.which("bash")


def test_template_file_exists():
    assert TEMPLATE_PATH.is_file()


@pytest.mark.parametrize("required", [
    "Type=notify",
    "NotifyAccess=main",
    "WatchdogSec=",
    "ExecStart=",
    "WorkingDirectory=",
    "EnvironmentFile=-",
    "StandardInput=null",
    "Restart=on-failure",
    "RestartSec=30",
    "StartLimitIntervalSec=600",
    "StartLimitBurst=5",
])
def test_service_template_declares_required_directives(required: str):
    assert required in TEMPLATE_TEXT


@pytest.mark.parametrize("forbidden", [
    # Same system-wide-kill guarantees as the worker's template.
    "wineserver -k", "wineserver --kill", "pkill", "killall", "taskkill",
])
def test_service_template_never_kills_anything_system_wide(forbidden: str):
    assert forbidden not in TEMPLATE_TEXT


def test_service_template_never_sends_stdout_to_the_bare_journal_default():
    """StandardOutput= must point at a regular file: a journal pipe that
    stalls is part of the ambiguity this fix sets out to eliminate."""
    assert "StandardOutput=journal" not in TEMPLATE_TEXT
    assert "StandardOutput=append:" in TEMPLATE_TEXT


def test_service_template_watchdog_sec_is_set_to_a_positive_value():
    lines = [line for line in TEMPLATE_TEXT.splitlines() if line.strip().startswith("WatchdogSec=")]
    assert len(lines) == 1
    value = lines[0].split("=", 1)[1].strip()
    assert value.isdigit() and int(value) > 0


def test_service_template_exec_start_uses_a_python_placeholder_not_wine():
    exec_start_lines = [line for line in TEMPLATE_TEXT.splitlines() if line.startswith("ExecStart=")]
    assert len(exec_start_lines) == 1
    assert "__VENV_PYTHON_LINUX_PATH__" in exec_start_lines[0]
    assert "wine" not in exec_start_lines[0].lower()


def test_service_template_shares_the_same_env_file_placeholder_as_the_worker():
    """Section: never hardcode or assume a validation DATABASE_PATH here —
    reuse the same __ENV_FILE__ placeholder as the worker's own template so
    both read the identical production .env."""
    worker_template = (DEPLOY_DIR / "trading-signal-bot-worker.service.template").read_text(encoding="utf-8")
    assert "EnvironmentFile=-__ENV_FILE__" in TEMPLATE_TEXT
    assert "EnvironmentFile=-__ENV_FILE__" in worker_template


def test_service_template_guards_against_the_observed_worker_smoke_db_incident():
    """The exact Contabo incident this audit's blocker list calls out:
    some path silently resolving to a phase8-validation/smoke-test path.
    ExecStartPre must refuse to start in that case, loudly. Checks all
    four variables the watchdog unit actually sets/reads — the SQLite
    isolation audit found that the original guard only checked
    DATABASE_PATH, which the watchdog stopped using entirely once
    WATCHDOG_HEARTBEAT_FILE/WATCHDOG_ALERTS_DATABASE_PATH/
    WATCHDOG_DAILY_INCIDENTS_FILE took over — so the exact class of
    incident this guard exists for could recur through any of those three
    without ever being caught."""
    exec_start_pre_lines = [
        line for line in TEMPLATE_TEXT.splitlines() if line.startswith("ExecStartPre=")
    ]
    assert exec_start_pre_lines, "falta un ExecStartPre que valide las rutas"
    guard_line = next((line for line in exec_start_pre_lines if "DATABASE_PATH" in line), None)
    assert guard_line is not None
    assert "phase8-validation" in guard_line
    assert "worker_smoke" in guard_line
    assert "exit 1" in guard_line
    for variable in (
        "DATABASE_PATH", "WATCHDOG_HEARTBEAT_FILE",
        "WATCHDOG_ALERTS_DATABASE_PATH", "WATCHDOG_DAILY_INCIDENTS_FILE",
    ):
        assert variable in guard_line, f"el guard no cubre ${variable}"


def _run_guard(env: dict[str, str]) -> subprocess.CompletedProcess:
    guard_line = next(
        line for line in TEMPLATE_TEXT.splitlines()
        if line.startswith("ExecStartPre=") and "DATABASE_PATH" in line
    )
    script = guard_line.removeprefix("ExecStartPre=")
    return subprocess.run(
        [BASH, "-c", script], capture_output=True, text=True, timeout=10,
        env={**os.environ, **env}, check=False,
    )


@pytest.mark.skipif(BASH is None, reason="bash no está disponible en PATH")
def test_guard_passes_clean_when_all_four_paths_look_like_production():
    result = _run_guard({
        "DATABASE_PATH": "data/signals.db",
        "WATCHDOG_HEARTBEAT_FILE": "ops_state/watchdog_heartbeat.json",
        "WATCHDOG_ALERTS_DATABASE_PATH": "ops_state/watchdog_alerts.db",
        "WATCHDOG_DAILY_INCIDENTS_FILE": "ops_state/watchdog_daily_incidents.json",
    })
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(BASH is None, reason="bash no está disponible en PATH")
@pytest.mark.parametrize("variable", [
    "WATCHDOG_HEARTBEAT_FILE", "WATCHDOG_ALERTS_DATABASE_PATH", "WATCHDOG_DAILY_INCIDENTS_FILE",
])
def test_guard_catches_a_smoke_test_path_on_any_of_the_three_new_variables(variable: str):
    """The regression this audit fixed: previously only DATABASE_PATH was
    checked, so a smoke-test path on any of these three slipped through
    silently."""
    env = {
        "DATABASE_PATH": "data/signals.db",
        "WATCHDOG_HEARTBEAT_FILE": "ops_state/watchdog_heartbeat.json",
        "WATCHDOG_ALERTS_DATABASE_PATH": "ops_state/watchdog_alerts.db",
        "WATCHDOG_DAILY_INCIDENTS_FILE": "ops_state/watchdog_daily_incidents.json",
    }
    env[variable] = "phase8-validation/worker_smoke.json"
    result = _run_guard(env)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "ERROR" in result.stdout + result.stderr


REQUIREMENTS_WATCHDOG_PATH = DEPLOY_DIR / "requirements-watchdog.txt"


def test_requirements_watchdog_file_exists_and_pins_every_line():
    assert REQUIREMENTS_WATCHDOG_PATH.is_file()
    lines = [
        line.strip() for line in REQUIREMENTS_WATCHDOG_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert lines, "requirements-watchdog.txt no debe quedar vacío de paquetes"
    for line in lines:
        assert "==" in line, f"dependencia sin versión fijada: {line}"


def _pinned_package_names(path: Path) -> set[str]:
    """Only the actual '==' requirement lines — never the surrounding
    prose, which legitimately names the excluded packages to explain why
    they are excluded (a naive whole-file substring check would then
    "find" them in its own comments)."""
    names = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "==" not in line:
            continue
        name, _, _ = line.partition("==")
        names.add(name.strip().lower())
    return names


@pytest.mark.parametrize("forbidden_package", ["metatrader5", "pandas", "numpy", "python-dateutil"])
def test_requirements_watchdog_never_pulls_in_worker_only_heavy_deps(forbidden_package: str):
    assert forbidden_package not in _pinned_package_names(REQUIREMENTS_WATCHDOG_PATH)


def test_requirements_watchdog_matches_the_pinned_lock_file_versions():
    """Never hand-pick different versions than the ones already verified
    together in requeriments-lock.txt ('pip check sin conflictos') — this
    file is a subset, not an independent resolution."""
    lock_pins = {}
    for line in (REPO_ROOT / "requeriments-lock.txt").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "==" not in line:
            continue
        name, version = line.split("==", 1)
        lock_pins[name.strip().lower()] = version.strip()

    for line in REQUIREMENTS_WATCHDOG_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, version = line.split("==", 1)
        name = name.strip().lower()
        assert name in lock_pins, f"{name} no aparece en requeriments-lock.txt"
        assert version.strip() == lock_pins[name], (
            f"{name} fijado en {version.strip()} aqui pero {lock_pins[name]} en requeriments-lock.txt"
        )
