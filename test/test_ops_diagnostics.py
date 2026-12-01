import sqlite3
from pathlib import Path

from ops.diagnostics import DiagnosticStatus, run_diagnostics


def _common_kwargs(tmp_path, **overrides):
    kwargs = {
        "repo_root": tmp_path, "database_path": tmp_path / "data" / "signals.db",
        "backup_dir": tmp_path / "backups", "backup_prefix": "signals",
        "logs_dir": tmp_path / "logs",
    }
    kwargs.update(overrides)
    return kwargs


def _by_name(items):
    return {item.name: item for item in items}


def test_missing_database_reports_not_verified_not_ok(tmp_path):
    items = run_diagnostics(**_common_kwargs(tmp_path))
    by_name = _by_name(items)
    assert by_name["worker_heartbeat"].status == DiagnosticStatus.NOT_VERIFIED
    assert by_name["sqlite_integrity"].status == DiagnosticStatus.NOT_VERIFIED
    assert by_name["schema_version"].status == DiagnosticStatus.NOT_VERIFIED
    # Never silently OK/HEALTHY for something that was never checked.
    assert all(item.status != DiagnosticStatus.OK for item in [by_name["worker_heartbeat"], by_name["sqlite_integrity"]])


def test_healthy_database_without_heartbeat_table_is_still_not_verified_for_worker(tmp_path):
    db_path = tmp_path / "data" / "signals.db"
    db_path.parent.mkdir(parents=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE signals (id INTEGER PRIMARY KEY)")
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    conn.close()

    items = run_diagnostics(**_common_kwargs(tmp_path))
    by_name = _by_name(items)
    assert by_name["sqlite_integrity"].status == DiagnosticStatus.OK
    assert by_name["schema_version"].status == DiagnosticStatus.OK
    assert by_name["worker_heartbeat"].status == DiagnosticStatus.NOT_VERIFIED


def test_newer_schema_version_than_code_is_an_error(tmp_path):
    from app.repositories.migrations import SCHEMA_VERSION

    db_path = tmp_path / "data" / "signals.db"
    db_path.parent.mkdir(parents=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE signals (id INTEGER PRIMARY KEY)")
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    conn.commit()
    conn.close()

    items = run_diagnostics(**_common_kwargs(tmp_path))
    assert _by_name(items)["schema_version"].status == DiagnosticStatus.ERROR


def test_corrupt_database_file_is_an_error(tmp_path):
    db_path = tmp_path / "data" / "signals.db"
    db_path.parent.mkdir(parents=True)
    db_path.write_bytes(b"not a real sqlite database at all")

    items = run_diagnostics(**_common_kwargs(tmp_path))
    assert _by_name(items)["sqlite_integrity"].status == DiagnosticStatus.ERROR


def test_fresh_heartbeat_reports_ok(tmp_path):
    from datetime import UTC, datetime

    db_path = tmp_path / "data" / "signals.db"
    db_path.parent.mkdir(parents=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("""CREATE TABLE heartbeats (
        id INTEGER PRIMARY KEY CHECK (id = 1), instance_id TEXT NOT NULL,
        recorded_at_utc TEXT NOT NULL, status TEXT NOT NULL,
        last_cycle_started_at_utc TEXT, last_cycle_finished_at_utc TEXT,
        mt5_connection_state TEXT, mt5_consecutive_failures INTEGER NOT NULL DEFAULT 0,
        sqlite_ok INTEGER NOT NULL DEFAULT 1, outbox_failed_count INTEGER NOT NULL DEFAULT 0
    )""")
    conn.execute(
        "INSERT INTO heartbeats (id, instance_id, recorded_at_utc, status, mt5_connection_state) "
        "VALUES (1, 'abc', ?, 'HEALTHY', 'CONNECTED')",
        (datetime.now(UTC).isoformat(),),
    )
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    conn.close()

    items = run_diagnostics(**_common_kwargs(tmp_path))
    by_name = _by_name(items)
    assert by_name["worker_heartbeat"].status == DiagnosticStatus.OK
    assert by_name["mt5_connection"].status == DiagnosticStatus.OK
    assert by_name["outbox"].status == DiagnosticStatus.OK


def test_stale_heartbeat_is_an_error(tmp_path):
    from datetime import UTC, datetime, timedelta

    db_path = tmp_path / "data" / "signals.db"
    db_path.parent.mkdir(parents=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("""CREATE TABLE heartbeats (
        id INTEGER PRIMARY KEY CHECK (id = 1), instance_id TEXT NOT NULL,
        recorded_at_utc TEXT NOT NULL, status TEXT NOT NULL,
        last_cycle_started_at_utc TEXT, last_cycle_finished_at_utc TEXT,
        mt5_connection_state TEXT, mt5_consecutive_failures INTEGER NOT NULL DEFAULT 0,
        sqlite_ok INTEGER NOT NULL DEFAULT 1, outbox_failed_count INTEGER NOT NULL DEFAULT 0
    )""")
    stale = datetime.now(UTC) - timedelta(hours=2)
    conn.execute(
        "INSERT INTO heartbeats (id, instance_id, recorded_at_utc, status) VALUES (1, 'abc', ?, 'HEALTHY')",
        (stale.isoformat(),),
    )
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    conn.close()

    items = run_diagnostics(**_common_kwargs(tmp_path, heartbeat_stale_after_seconds=180))
    assert _by_name(items)["worker_heartbeat"].status == DiagnosticStatus.ERROR


def test_logs_directory_created_and_writable(tmp_path):
    items = run_diagnostics(**_common_kwargs(tmp_path))
    logs_item = _by_name(items)["logs_directory"]
    assert logs_item.status == DiagnosticStatus.OK
    assert (tmp_path / "logs").is_dir()


def test_no_item_ever_exposes_a_secret_looking_value(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:AAAA-super-secret-token-value")
    items = run_diagnostics(**_common_kwargs(tmp_path))
    for item in items:
        assert "super-secret-token-value" not in item.detail


def test_pip_check_skipped_by_default_is_not_verified(tmp_path):
    items = run_diagnostics(**_common_kwargs(tmp_path))
    assert _by_name(items)["dependencies"].status == DiagnosticStatus.NOT_VERIFIED


def test_pip_check_deep_runs_and_reports_ok(tmp_path):
    items = run_diagnostics(**_common_kwargs(tmp_path), deep=True)
    # pip check against this same, already-locked environment must pass.
    assert _by_name(items)["dependencies"].status == DiagnosticStatus.OK


def test_git_commit_not_verified_when_git_unavailable(monkeypatch):

    import ops.diagnostics as module

    def _raise(*_args, **_kwargs):
        raise FileNotFoundError("git no encontrado")

    monkeypatch.setattr(module.subprocess, "run", _raise)
    item = module._git_commit(Path("."))
    assert item.status == DiagnosticStatus.NOT_VERIFIED


def test_git_commit_not_verified_on_nonzero_exit(monkeypatch, tmp_path):
    import ops.diagnostics as module

    class _FakeResult:
        returncode = 128
        stdout = ""
        stderr = "fatal: not a git repository"

    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: _FakeResult())
    item = module._git_commit(tmp_path)
    assert item.status == DiagnosticStatus.NOT_VERIFIED
    assert "not a git repository" in item.detail


def test_pip_check_not_verified_when_subprocess_fails(monkeypatch):
    import ops.diagnostics as module

    def _raise(*_args, **_kwargs):
        raise OSError("no se pudo lanzar el intérprete")

    monkeypatch.setattr(module.subprocess, "run", _raise)
    item = module._pip_check(True)
    assert item.status == DiagnosticStatus.NOT_VERIFIED


def test_pip_check_error_on_broken_requirements(monkeypatch):
    import ops.diagnostics as module

    class _FakeResult:
        returncode = 1
        stdout = "package X has requirement Y, but you have Z"
        stderr = ""

    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: _FakeResult())
    item = module._pip_check(True)
    assert item.status == DiagnosticStatus.ERROR
    assert "requirement" in item.detail


def test_heartbeat_mt5_not_verified_when_state_missing(tmp_path):
    from datetime import UTC, datetime

    db_path = tmp_path / "data" / "signals.db"
    db_path.parent.mkdir(parents=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("""CREATE TABLE heartbeats (
        id INTEGER PRIMARY KEY CHECK (id = 1), instance_id TEXT NOT NULL,
        recorded_at_utc TEXT NOT NULL, status TEXT NOT NULL,
        last_cycle_started_at_utc TEXT, last_cycle_finished_at_utc TEXT,
        mt5_connection_state TEXT, mt5_consecutive_failures INTEGER NOT NULL DEFAULT 0,
        sqlite_ok INTEGER NOT NULL DEFAULT 1, outbox_failed_count INTEGER NOT NULL DEFAULT 0
    )""")
    conn.execute(
        "INSERT INTO heartbeats (id, instance_id, recorded_at_utc, status) VALUES (1, 'abc', ?, 'DEGRADED')",
        (datetime.now(UTC).isoformat(),),
    )
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    conn.close()

    items = run_diagnostics(**_common_kwargs(tmp_path))
    by_name = _by_name(items)
    assert by_name["mt5_connection"].status == DiagnosticStatus.NOT_VERIFIED
    assert by_name["worker_heartbeat"].status == DiagnosticStatus.WARNING  # worker status DEGRADED


def test_heartbeat_mt5_warning_and_outbox_warning(tmp_path):
    from datetime import UTC, datetime

    db_path = tmp_path / "data" / "signals.db"
    db_path.parent.mkdir(parents=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("""CREATE TABLE heartbeats (
        id INTEGER PRIMARY KEY CHECK (id = 1), instance_id TEXT NOT NULL,
        recorded_at_utc TEXT NOT NULL, status TEXT NOT NULL,
        last_cycle_started_at_utc TEXT, last_cycle_finished_at_utc TEXT,
        mt5_connection_state TEXT, mt5_consecutive_failures INTEGER NOT NULL DEFAULT 0,
        sqlite_ok INTEGER NOT NULL DEFAULT 1, outbox_failed_count INTEGER NOT NULL DEFAULT 0
    )""")
    conn.execute(
        "INSERT INTO heartbeats (id, instance_id, recorded_at_utc, status, mt5_connection_state, "
        "outbox_failed_count) VALUES (1, 'abc', ?, 'HEALTHY', 'RECONNECTING', 5)",
        (datetime.now(UTC).isoformat(),),
    )
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    conn.close()

    items = run_diagnostics(**_common_kwargs(tmp_path, outbox_failed_threshold=3))
    by_name = _by_name(items)
    assert by_name["mt5_connection"].status == DiagnosticStatus.WARNING
    assert by_name["outbox"].status == DiagnosticStatus.WARNING


def test_logs_directory_not_writable_is_an_error(tmp_path):
    # A file sitting where the logs directory should be makes mkdir() raise.
    blocking_file = tmp_path / "logs"
    blocking_file.write_text("not a directory", encoding="utf-8")

    items = run_diagnostics(**_common_kwargs(tmp_path, logs_dir=blocking_file))
    assert _by_name(items)["logs_directory"].status == DiagnosticStatus.ERROR


def test_disk_space_not_verified_when_disk_usage_raises(tmp_path, monkeypatch):
    import ops.diagnostics as module

    monkeypatch.setattr(module.shutil, "disk_usage", lambda _path: (_ for _ in ()).throw(OSError("no disk")))
    items = run_diagnostics(**_common_kwargs(tmp_path))
    assert _by_name(items)["disk_space"].status == DiagnosticStatus.NOT_VERIFIED


def test_last_backup_warning_when_stale(tmp_path):
    import os
    import time

    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    old_backup = backup_dir / "signals-20200101T000000Z.db"
    old_backup.write_bytes(b"x")
    old_time = time.time() - 48 * 3600
    os.utime(old_backup, (old_time, old_time))

    items = run_diagnostics(**_common_kwargs(tmp_path, backup_warn_older_than_hours=36))
    assert _by_name(items)["last_backup"].status == DiagnosticStatus.WARNING


def test_print_report_returns_worst_status_exit_code(capsys):
    from ops.diagnostics import DiagnosticItem, _print_report

    items = [
        DiagnosticItem("a", DiagnosticStatus.OK, "fine"),
        DiagnosticItem("b", DiagnosticStatus.WARNING, "careful"),
    ]
    exit_code = _print_report(items)
    assert exit_code == 1
    captured = capsys.readouterr()
    assert "WARNING" in captured.out
    assert "Resultado global: WARNING" in captured.out


def test_print_report_error_status_exits_2(capsys):
    from ops.diagnostics import DiagnosticItem, _print_report

    items = [DiagnosticItem("a", DiagnosticStatus.ERROR, "broken")]
    assert _print_report(items) == 2


def test_main_cli_runs_end_to_end_against_empty_directory(tmp_path, capsys, monkeypatch):
    from ops.diagnostics import main

    monkeypatch.chdir(tmp_path)
    exit_code = main([
        "--repo-root", str(tmp_path), "--database-path", str(tmp_path / "data" / "signals.db"),
        "--backup-dir", str(tmp_path / "backups"), "--backup-prefix", "signals",
        "--logs-dir", str(tmp_path / "logs"),
    ])
    captured = capsys.readouterr()
    assert "Resultado global" in captured.out
    assert exit_code in (0, 1, 2)
