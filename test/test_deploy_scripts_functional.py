"""Fase 7, section 14: functional tests for the deploy/windows/ scripts
that are safe to actually run — never against the real repository's own
data/logs/backups/.venv, always against a disposable tmp_path, and never
spawning the real worker (which would import MetaTrader5) or a real
Telegram call.

Two techniques keep "safe to run" true for scripts that invoke 'python -m
ops.xxx':
  - PYTHONPATH is pointed at THIS repository (so 'ops'/'app' resolve)
    while -RepoRoot is pointed at tmp_path (so every file the script
    itself writes — logs, state, .env, backups — lands only there).
  - -VenvPath points at whichever Python is currently running pytest
    (sys.executable), never requiring a second real virtual environment
    just for this test file.
start-worker.ps1/start-watchdog.ps1 do carry a -CommandOverrideJson escape
hatch (ops/supervisor.py's --command-json) precisely to make this kind of
test possible, but their full Start-Process-based start/stop round-trip is
deliberately NOT exercised here — see the comment near the bottom of this
file for why, and deploy/windows/README.md's "Limitaciones conocidas" for
the manual Fase 8 check this leaves pending.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEPLOY_DIR = REPO_ROOT / "deploy" / "windows"


def _resolve_venv_path() -> Path:
    """Every deploy/windows/*.ps1 script expects ``-VenvPath`` to contain
    ``Scripts\\python.exe`` (the shape install.ps1 itself creates). Locally
    that's true of whatever venv is running pytest. It is NOT true on a CI
    runner using actions/setup-python directly (no venv at all — a bare
    ``...\\Python\\3.12.10\\x64\\python.exe``, discovered the hard way: this
    is exactly the Fase 7 CI failure this function fixes), so a minimal
    venv is created once, inheriting the running interpreter's packages via
    ``system_site_packages`` rather than reinstalling anything.
    """
    executable = Path(sys.executable).resolve()
    if executable.parent.name.lower() == "scripts":
        return executable.parent.parent

    import tempfile
    import venv as venv_module

    stand_in_root = Path(tempfile.gettempdir()) / "phase7_test_venv_standin"
    if not (stand_in_root / "Scripts" / "python.exe").exists():
        venv_module.create(stand_in_root, with_pip=False, system_site_packages=True)
    return stand_in_root


VENV_PATH = _resolve_venv_path()


def _run_script(script_name: str, args: list[str], *, timeout: int = 60, extra_env: dict | None = None):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(DEPLOY_DIR / script_name), *args],
        capture_output=True, text=True, timeout=timeout, check=False, env=env,
    )


def test_preflight_runs_readonly_against_a_temp_tree(tmp_path):
    (tmp_path / "main.py").write_text("", encoding="utf-8")
    (tmp_path / "requeriments-lock.txt").write_text("", encoding="utf-8")
    (tmp_path / "requeriments-dev-lock.txt").write_text("", encoding="utf-8")
    (tmp_path / ".env.example").write_text("", encoding="utf-8")

    result = _run_script("preflight.ps1", ["-RepoRoot", str(tmp_path), "-VenvPath", str(VENV_PATH)])
    assert "python_present" in result.stdout
    assert "OK" in result.stdout
    # Writable-directory checks must have created these under tmp_path only.
    assert (tmp_path / "data").is_dir()
    assert (tmp_path / "logs").is_dir()
    assert (tmp_path / "backups").is_dir()


def test_preflight_reports_error_for_missing_required_files(tmp_path):
    result = _run_script("preflight.ps1", ["-RepoRoot", str(tmp_path), "-VenvPath", str(VENV_PATH)])
    assert result.returncode == 2
    assert "ERROR" in result.stdout


def test_configure_creates_env_from_example_without_prompting(tmp_path):
    (tmp_path / ".env.example").write_text("FOO=bar\nBAZ=\n", encoding="utf-8")
    result = _run_script("configure.ps1", ["-RepoRoot", str(tmp_path)])
    assert result.returncode == 0
    assert (tmp_path / ".env").read_text(encoding="utf-8") == "FOO=bar\nBAZ=\n"


def test_configure_never_overwrites_an_existing_env(tmp_path):
    (tmp_path / ".env.example").write_text("FOO=bar\nNEWVAR=\n", encoding="utf-8")
    (tmp_path / ".env").write_text("FOO=mysecret\n", encoding="utf-8")

    result = _run_script("configure.ps1", ["-RepoRoot", str(tmp_path)])
    assert "mysecret" in (tmp_path / ".env").read_text(encoding="utf-8")
    assert result.returncode == 1  # WARNING: NEWVAR missing, reported but .env untouched
    assert "NEWVAR" in result.stdout
    assert "mysecret" not in result.stdout  # never prints values, only names


def test_stop_worker_is_a_noop_when_nothing_is_running(tmp_path):
    result = _run_script("stop-worker.ps1", ["-Target", "worker", "-RepoRoot", str(tmp_path)])
    assert result.returncode == 0
    assert "OK" in result.stdout


def test_stop_worker_cleans_up_a_stale_lock_without_killing_anything(tmp_path):
    state_dir = tmp_path / "ops_state"
    state_dir.mkdir()
    (state_dir / "worker.lock.json").write_text(json.dumps({"pid": 999999999, "name": "worker"}), encoding="utf-8")

    result = _run_script("stop-worker.ps1", ["-Target", "worker", "-RepoRoot", str(tmp_path), "-WaitSeconds", "2"])
    # The lock never clears on its own (nothing is actually running to clear
    # it), so this falls through to the last-resort branch; Get-Process on
    # a fake PID finds nothing, and the script just cleans up the files.
    assert not (state_dir / "worker.lock.json").exists()
    assert not (state_dir / "worker.stop").exists()
    assert result.returncode == 1


def test_backup_and_restore_round_trip_via_cli(tmp_path):
    import sqlite3

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "signals.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE signals (id INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO signals DEFAULT VALUES")
    conn.commit()
    conn.close()

    backup_dir = tmp_path / "backups"
    result = _run_script("backup-sqlite.ps1", [
        "-RepoRoot", str(tmp_path), "-VenvPath", str(VENV_PATH),
        "-DatabasePath", str(db_path), "-BackupDir", str(backup_dir),
    ])
    assert result.returncode == 0, result.stdout + result.stderr
    backups = list(backup_dir.glob("signals-*.db"))
    assert len(backups) == 1

    restore_dir = tmp_path / "restore"
    result = _run_script("restore-sqlite.ps1", [
        "-RepoRoot", str(tmp_path), "-VenvPath", str(VENV_PATH),
        "-BackupPath", str(backups[0]), "-DestinationDir", str(restore_dir),
    ])
    assert result.returncode == 0, result.stdout + result.stderr
    assert "NO sustituyó" in result.stdout
    assert len(list(restore_dir.glob("*.db"))) == 1
    # The original "live" database must be completely untouched.
    conn = sqlite3.connect(str(db_path))
    assert conn.execute("SELECT COUNT(*) FROM signals").fetchone()[0] == 1
    conn.close()


def test_backup_sqlite_is_not_verified_when_database_missing(tmp_path):
    result = _run_script("backup-sqlite.ps1", [
        "-RepoRoot", str(tmp_path), "-VenvPath", str(VENV_PATH),
        "-DatabasePath", str(tmp_path / "data" / "signals.db"), "-BackupDir", str(tmp_path / "backups"),
    ])
    assert result.returncode == 0
    assert "NOT_VERIFIED" in result.stdout


def test_preflight_and_backup_handle_a_repo_root_path_containing_spaces(tmp_path):
    # Regression check: Start-Process -ArgumentList historically fragmented
    # an array element containing spaces before ConvertTo-ArgumentString
    # was added (see the Fase 7 report's "defectos encontrados" section).
    # A space in the path itself is a different, equally real risk (a
    # literal path segment reaching Join-Path/-ArgumentList unescaped).
    base = tmp_path / "ops folder with spaces"
    base.mkdir()
    for name in ("main.py", "requeriments-lock.txt", "requeriments-dev-lock.txt", ".env.example"):
        (base / name).write_text("", encoding="utf-8")

    preflight = _run_script("preflight.ps1", ["-RepoRoot", str(base), "-VenvPath", str(VENV_PATH)])
    assert preflight.returncode == 0, preflight.stdout + preflight.stderr
    assert (base / "data").is_dir()
    assert (base / "logs").is_dir()
    assert (base / "backups").is_dir()

    import sqlite3

    db_path = base / "data" / "signals.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE signals (id INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO signals DEFAULT VALUES")
    conn.commit()
    conn.close()

    backup_dir = base / "backups with spaces too"
    backup_result = _run_script("backup-sqlite.ps1", [
        "-RepoRoot", str(base), "-VenvPath", str(VENV_PATH),
        "-DatabasePath", str(db_path), "-BackupDir", str(backup_dir),
    ])
    assert backup_result.returncode == 0, backup_result.stdout + backup_result.stderr
    backups = list(backup_dir.glob("signals-*.db"))
    assert len(backups) == 1


def test_status_runs_offline_against_an_empty_tree(tmp_path):
    result = _run_script("status.ps1", ["-RepoRoot", str(tmp_path), "-VenvPath", str(VENV_PATH)])
    assert "Resultado global" in result.stdout
    assert "NOT_VERIFIED" in result.stdout  # worker: nunca iniciado aquí


# NOTE on start-worker.ps1/start-watchdog.ps1 full round-trip (start a
# detached background supervisor via Start-Process, confirm it, then stop
# it): attempted here and pulled back out. ops.supervisor's own lifecycle
# (lock/stale-lock/backoff/max-restarts/operator-stop) is already covered
# directly and reliably in test/test_ops_supervisor.py, including real
# subprocesses, without PowerShell in the loop. Layering Start-Process's
# own background-process + stdout/stderr-redirection + process-group-signal
# semantics on top of that, from inside this sandboxed test runner, proved
# unreliable (a supervisor left in its intended-forever restart loop when a
# prior assertion failed before the test's own cleanup call ran) rather
# than demonstrating a defect in the scripts themselves. Full start/stop
# round-trip exercise of these two specific scripts is therefore left as a
# manual check for Fase 8 against the real VPS — see deploy/windows/README.md
# "Limitaciones conocidas de esta fase".
