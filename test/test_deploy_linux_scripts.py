"""Fase 8, section 14 (mirroring Fase 7's test/test_deploy_scripts_*.py):
static and functional validation of deploy/linux/ without ever touching
Wine or a real MT5 terminal.

Every functional check below runs the spawn-and-signal sequence inside a
SINGLE top-level bash.exe process (one subprocess.run call executing a
composite script that itself backgrounds the fake worker, then calls
stop-worker.sh as a child of that same process). This is deliberate, not
stylistic: MSYS2's PID bookkeeping on Windows is scoped to one process
tree, so a PID backgrounded by one bash.exe invocation is NOT visible to
``kill -0``/``kill -TERM`` from an unrelated, separately-spawned bash.exe —
confirmed empirically while writing this file. Keeping spawn-and-signal
within one process tree sidesteps that Windows-only testing artifact
entirely; it has no bearing on the real target (a native Ubuntu 24.04
systemd host, where this is a non-issue).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DEPLOY_DIR = REPO_ROOT / "deploy" / "linux"
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="bash no está disponible en PATH")


def _env(stop_request_file: str, stop_timeout_seconds: str) -> dict[str, str]:
    """The script's own PATH/SYSTEMROOT/etc. must survive (bash.exe itself
    needs them to start under MSYS2 on Windows) — only add to it, never
    replace it outright."""
    return {**os.environ, "STOP_REQUEST_FILE": stop_request_file, "STOP_TIMEOUT_SECONDS": stop_timeout_seconds}


def _sh_files() -> list[Path]:
    return sorted(DEPLOY_DIR.rglob("*.sh"))


@pytest.mark.parametrize("script", _sh_files(), ids=lambda p: p.name)
def test_shell_script_has_no_syntax_errors(script: Path):
    result = subprocess.run(
        [BASH, "-n", str(script)], capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, f"Errores de sintaxis en {script}:\n{result.stdout}\n{result.stderr}"


def test_at_least_the_expected_files_are_present():
    names = {p.name for p in DEPLOY_DIR.iterdir() if p.is_file()}
    expected = {"stop-worker.sh", "trading-signal-bot-worker.service.template", "README.md"}
    assert expected.issubset(names), f"Faltan archivos esperados: {expected - names}"


def test_stop_worker_script_is_executable_bit_set_or_at_least_readable():
    # On a Windows checkout the POSIX executable bit is meaningless (git
    # tracks it, but NTFS has no concept of it); this just confirms the
    # file is plain, readable shell text, not e.g. accidentally saved with
    # a BOM or CRLF-only line endings that would break '#!/usr/bin/env bash'.
    text = (DEPLOY_DIR / "stop-worker.sh").read_text(encoding="utf-8")
    assert text.startswith("#!/usr/bin/env bash")
    assert "\r\n" not in text


SERVICE_TEMPLATE_TEXT = (DEPLOY_DIR / "trading-signal-bot-worker.service.template").read_text(encoding="utf-8")


@pytest.mark.parametrize("required", [
    "Type=simple", "ExecStart=", "ExecStop=", "ExecStartPre=",
    "KillMode=process", "TimeoutStopSec=", "WorkingDirectory=",
    "Restart=on-failure", "$MAINPID",
    # Validated against Contabo (section: "reinicio automático compatible
    # con systemd") — a bounded restart budget, never an infinite
    # crash loop, with enough settle time for Wine/wineserver/MT5
    # between attempts.
    "RestartSec=30", "StartLimitIntervalSec=600", "StartLimitBurst=5",
])
def test_service_template_declares_required_directives(required: str):
    assert required in SERVICE_TEMPLATE_TEXT


@pytest.mark.parametrize("forbidden", [
    "wineserver -k", "wineserver --kill", "pkill", "killall", "taskkill",
])
def test_service_template_never_kills_anything_system_wide(forbidden: str):
    """Section 5: 'No cierre globalmente wineserver' / 'No termine
    procesos de MT5' — this is the static half of that guarantee; the
    functional tests below exercise the dynamic half (stop-worker.sh's
    own scoped-kill fallback)."""
    assert forbidden not in SERVICE_TEMPLATE_TEXT


@pytest.mark.parametrize("forbidden", [
    "wineserver -k", "wineserver --kill", "pkill", "killall", "taskkill",
])
def test_stop_worker_script_never_kills_anything_system_wide(forbidden: str):
    text = (DEPLOY_DIR / "stop-worker.sh").read_text(encoding="utf-8")
    assert forbidden not in text


def test_service_template_never_declares_killmode_control_group_or_mixed():
    # The one line that matters most for section 5: must be exactly
    # 'process', never left at the default (control-group) or 'mixed'
    # (both would let a systemd-initiated kill reach the whole cgroup).
    kill_mode_lines = [line for line in SERVICE_TEMPLATE_TEXT.splitlines() if line.strip().startswith("KillMode=")]
    assert kill_mode_lines == ["KillMode=process"]


def _run_stop_worker_scenario(script: str, *, env: dict[str, str], timeout: int = 20) -> subprocess.CompletedProcess:
    return subprocess.run(
        [BASH, "-c", script], capture_output=True, text=True, timeout=timeout,
        cwd=str(REPO_ROOT), env=env, check=False,
    )


def test_stop_worker_waits_for_a_well_behaved_process_without_ever_signalling_it(tmp_path):
    """Happy path: the target process watches the same sentinel file
    main.py's own asyncio loop polls, and exits on its own well within
    the timeout. stop-worker.sh must never escalate to SIGTERM/SIGKILL."""
    stop_file = (tmp_path / "worker.stop").as_posix()
    env = _env(stop_file, "30")
    script = f"""
set -e
while [ ! -f "{stop_file}" ]; do sleep 0.05; done &
PID=$!
bash deploy/linux/stop-worker.sh "$PID"
echo "EXIT_CODE=$?"
sleep 0.2
if kill -0 "$PID" 2>/dev/null; then echo "WORKER_ALIVE=yes"; else echo "WORKER_ALIVE=no"; fi
"""
    result = _run_stop_worker_scenario(script, env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "EXIT_CODE=0" in result.stdout
    assert "WORKER_ALIVE=no" in result.stdout
    assert "SIGTERM" not in result.stdout
    assert "SIGKILL" not in result.stdout


def test_stop_worker_is_idempotent_when_the_request_file_already_exists(tmp_path):
    """Section 7: 'idempotencia de la solicitud' at the script level — a
    retried ExecStop (file already written by a previous attempt) must
    behave the same way, never error on an already-existing file."""
    stop_file = (tmp_path / "worker.stop").as_posix()
    (tmp_path / "worker.stop").touch()  # as if a previous ExecStop attempt already wrote it
    env = _env(stop_file, "30")
    # A short-lived process (independent of the pre-existing file, which
    # only this script's own re-touch of it is under test here) so
    # stop-worker.sh reaches its ": > $STOP_FILE" line against an
    # already-existing file and still confirms an ordered exit.
    script = """
(sleep 0.3) &
PID=$!
bash deploy/linux/stop-worker.sh "$PID"
echo "EXIT_CODE=$?"
"""
    result = _run_stop_worker_scenario(script, env=env, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "EXIT_CODE=0" in result.stdout
    assert "SIGTERM" not in result.stdout


def test_stop_worker_escalates_only_against_the_exact_pid_and_never_the_decoy(tmp_path):
    """Section 7: 'timeout y fallo de apagado' + section 5's safety
    property together: a process that never reacts to the stop file must
    be escalated past SIGTERM to SIGKILL, but an unrelated decoy process
    (standing in for wineserver/MT5, started independently of this
    worker) must survive completely untouched."""
    stop_file = (tmp_path / "worker.stop").as_posix()
    env = _env(stop_file, "1")
    script = """
sleep 120 &
PID=$!
sleep 120 &
DECOY=$!
bash deploy/linux/stop-worker.sh "$PID"
echo "EXIT_CODE=$?"
sleep 0.3
if kill -0 "$PID" 2>/dev/null; then echo "WORKER_ALIVE=yes"; else echo "WORKER_ALIVE=no"; fi
if kill -0 "$DECOY" 2>/dev/null; then echo "DECOY_ALIVE=yes"; else echo "DECOY_ALIVE=no"; fi
kill -KILL "$DECOY" 2>/dev/null || true
"""
    result = _run_stop_worker_scenario(script, env=env, timeout=30)
    assert "SIGTERM" in result.stdout
    assert "WORKER_ALIVE=no" in result.stdout
    assert "DECOY_ALIVE=yes" in result.stdout, (
        "El decoy (wineserver/MT5 simulado) no debió verse afectado por el "
        f"apagado del worker:\n{result.stdout}\n{result.stderr}"
    )


def test_stop_worker_returns_immediately_when_the_pid_is_already_gone(tmp_path):
    stop_file = (tmp_path / "worker.stop").as_posix()
    env = _env(stop_file, "5")
    script = """
sleep 0.05 &
PID=$!
wait "$PID"
bash deploy/linux/stop-worker.sh "$PID"
echo "EXIT_CODE=$?"
"""
    result = _run_stop_worker_scenario(script, env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "EXIT_CODE=0" in result.stdout
    assert "ya no existe" in result.stdout
    # Never written: a PID that is already gone needs no stop request at all.
    assert not (tmp_path / "worker.stop").exists()


def test_stop_worker_does_nothing_when_mainpid_is_empty(tmp_path):
    """systemd can invoke ExecStop with $MAINPID already empty — e.g. the
    worker crashed/exited on its own between systemd noticing and running
    ExecStop. Must log the event, exit 0 (nothing to do, not an error),
    never send any signal, and never create the stop-request file."""
    stop_file = (tmp_path / "worker.stop").as_posix()
    env = _env(stop_file, "5")
    script = """
bash deploy/linux/stop-worker.sh ""
echo "EXIT_CODE=$?"
"""
    result = _run_stop_worker_scenario(script, env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "EXIT_CODE=0" in result.stdout
    assert "MAINPID" in result.stdout
    assert "SIGTERM" not in result.stdout
    assert "SIGKILL" not in result.stdout
    assert not (tmp_path / "worker.stop").exists()


def test_stop_worker_does_nothing_when_mainpid_is_missing_entirely(tmp_path):
    """Same guarantee when the argument is omitted outright, not just
    empty — some systemd versions may drop the token rather than pass an
    empty string."""
    stop_file = (tmp_path / "worker.stop").as_posix()
    env = _env(stop_file, "5")
    script = """
bash deploy/linux/stop-worker.sh
echo "EXIT_CODE=$?"
"""
    result = _run_stop_worker_scenario(script, env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "EXIT_CODE=0" in result.stdout
    assert not (tmp_path / "worker.stop").exists()


@pytest.mark.parametrize("invalid_pid", ["0", "1", "-1", "-123", "abc", "12abc", "1.5"])
def test_stop_worker_rejects_invalid_pids_without_signalling_or_writing_the_file(tmp_path, invalid_pid: str):
    """Section 3: reject PID 0 (would signal this script's own process
    group), PID 1 (init/systemd), negative PIDs (process-group signalling
    in kill(1)) and non-numeric garbage — all without ever calling kill
    or touching the stop-request sentinel."""
    stop_file = (tmp_path / "worker.stop").as_posix()
    env = _env(stop_file, "5")
    script = f"""
bash deploy/linux/stop-worker.sh "{invalid_pid}"
echo "EXIT_CODE=$?"
"""
    result = _run_stop_worker_scenario(script, env=env)
    assert "EXIT_CODE=1" in result.stdout, result.stdout + result.stderr
    assert "ERROR" in result.stdout
    assert "SIGTERM" not in result.stdout
    assert "SIGKILL" not in result.stdout
    assert not (tmp_path / "worker.stop").exists()


def test_stop_worker_handles_an_unexpected_termination_while_waiting(tmp_path):
    """'Terminación inesperada': the target process is killed by something
    other than the stop-request file (e.g. an out-of-memory kill, a crash)
    while stop-worker.sh is in its wait loop. Must be detected as an
    ordinary confirmed exit, never treated as a timeout/escalation."""
    stop_file = (tmp_path / "worker.stop").as_posix()
    env = _env(stop_file, "30")
    script = """
sleep 120 &
PID=$!
( sleep 0.3; kill -KILL "$PID" 2>/dev/null ) &
bash deploy/linux/stop-worker.sh "$PID"
echo "EXIT_CODE=$?"
"""
    result = _run_stop_worker_scenario(script, env=env, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "EXIT_CODE=0" in result.stdout
    assert "apagado ordenado confirmado" in result.stdout
    assert "SIGTERM" not in result.stdout
    assert "SIGKILL" not in result.stdout
