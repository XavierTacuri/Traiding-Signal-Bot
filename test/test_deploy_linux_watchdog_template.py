"""PR #12: static regression tests for deploy/linux/trading-watchdog.service.template.

Mirrors test_deploy_linux_scripts.py's style for the worker's template.
These are deliberately text-level checks (never installs or starts the
unit) — the goal is to make the Contabo incident's root cause (the
watchdog running under Wine, with no systemd-level liveness check) fail
CI if it is ever reintroduced, not to validate systemd itself.
"""

from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DEPLOY_DIR = REPO_ROOT / "deploy" / "linux"
TEMPLATE_PATH = DEPLOY_DIR / "trading-watchdog.service.template"
TEMPLATE_TEXT = TEMPLATE_PATH.read_text(encoding="utf-8")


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
