import sqlite3

import pytest

from ops.sqlite_backup import (
    BackupError,
    InsufficientDiskSpaceError,
    RestoreError,
    backup_database,
    list_backups,
    main,
    restore_backup,
    verify_backup,
)


def _make_database(path, *, rows=3):
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(
            "CREATE TABLE signals (id INTEGER PRIMARY KEY, symbol TEXT NOT NULL)"
        )
        for i in range(rows):
            conn.execute("INSERT INTO signals (symbol) VALUES (?)", (f"EURUSD{i}",))
        conn.execute("PRAGMA user_version = 2")
        conn.commit()
    finally:
        conn.close()
    return path


def test_backup_produces_verified_file_with_manifest(tmp_path):
    source = _make_database(tmp_path / "signals.db")
    backup_dir = tmp_path / "backups"

    result = backup_database(source, backup_dir, label="signals")

    assert result.path.is_file()
    assert result.manifest_path.is_file()
    assert result.schema_version == 2
    assert result.table_counts["signals"] == 3

    verify = verify_backup(result.path)
    assert verify.ok
    assert verify.sha256_matches_manifest is True


def test_backup_captures_data_written_through_wal(tmp_path):
    source = _make_database(tmp_path / "signals.db", rows=1)
    # Simulate a writer actively using the live connection (WAL mode) while
    # the backup runs, instead of copying a quiescent file.
    writer = sqlite3.connect(str(source))
    writer.execute("INSERT INTO signals (symbol) VALUES ('GBPUSD')")
    writer.commit()

    try:
        result = backup_database(source, tmp_path / "backups")
        assert result.table_counts["signals"] == 2
    finally:
        writer.close()


def test_backup_missing_source_raises(tmp_path):
    with pytest.raises(BackupError):
        backup_database(tmp_path / "does_not_exist.db", tmp_path / "backups")


def test_backup_retention_prunes_oldest_first(tmp_path, monkeypatch):
    source = _make_database(tmp_path / "signals.db")
    backup_dir = tmp_path / "backups"

    clock_state = {"tick": 0}

    def fake_clock():
        from datetime import UTC, datetime, timedelta
        clock_state["tick"] += 1
        return datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=clock_state["tick"])

    results = [backup_database(source, backup_dir, label="signals", keep=2, clock=fake_clock) for _ in range(4)]

    remaining = list_backups(backup_dir, "signals")
    assert len(remaining) == 2
    # The two most recently created backups survive.
    assert {p.name for p in remaining} == {results[-1].path.name, results[-2].path.name}
    for pruned in results[0:2]:
        assert not pruned.path.exists()
        assert not pruned.manifest_path.exists()


def test_backup_refuses_when_disk_space_insufficient(tmp_path, monkeypatch):
    source = _make_database(tmp_path / "signals.db")
    import ops.sqlite_backup as module

    monkeypatch.setattr(module.shutil, "disk_usage", lambda _path: type("U", (), {"free": 10})())
    with pytest.raises(InsufficientDiskSpaceError):
        backup_database(source, tmp_path / "backups")


def test_backup_rejects_a_corrupt_destination_without_touching_previous_backup(tmp_path, monkeypatch):
    source = _make_database(tmp_path / "signals.db")
    backup_dir = tmp_path / "backups"
    good = backup_database(source, backup_dir, label="signals")

    import ops.sqlite_backup as module

    with monkeypatch.context() as patched:
        patched.setattr(module, "_run_checks", lambda _path: ("ok", "corruption detected"))
        with pytest.raises(BackupError):
            backup_database(source, backup_dir, label="signals")
    # _run_checks is back to the real implementation outside the `with` —
    # verifying the untouched previous backup must use real integrity logic.

    assert good.path.is_file()
    assert verify_backup(good.path).ok


def test_restore_writes_a_new_file_never_overwrites_destination(tmp_path):
    source = _make_database(tmp_path / "signals.db")
    backup_dir = tmp_path / "backups"
    result = backup_database(source, backup_dir, label="signals")

    restore_dir = tmp_path / "restore"
    restored = restore_backup(result.path, restore_dir)

    assert restored.is_file()
    assert restored.parent == restore_dir
    conn = sqlite3.connect(str(restored))
    try:
        assert conn.execute("SELECT COUNT(*) FROM signals").fetchone()[0] == 3
    finally:
        conn.close()


def test_restore_refuses_an_unverified_backup(tmp_path):
    fake_backup = tmp_path / "broken.db"
    fake_backup.write_bytes(b"not a real sqlite file")
    with pytest.raises(RestoreError):
        restore_backup(fake_backup, tmp_path / "restore")


def test_restore_missing_backup_raises(tmp_path):
    with pytest.raises(RestoreError):
        restore_backup(tmp_path / "missing.db", tmp_path / "restore")


def test_verify_backup_detects_tampering(tmp_path):
    source = _make_database(tmp_path / "signals.db")
    backup_dir = tmp_path / "backups"
    result = backup_database(source, backup_dir, label="signals")

    # Tamper with the backup after the fact without touching the manifest.
    conn = sqlite3.connect(str(result.path))
    conn.execute("INSERT INTO signals (symbol) VALUES ('TAMPERED')")
    conn.commit()
    conn.close()

    verify = verify_backup(result.path)
    assert verify.sha256_matches_manifest is False
    assert not verify.ok


def test_cli_backup_verify_list_restore_round_trip(tmp_path, capsys):
    source = _make_database(tmp_path / "signals.db")
    backup_dir = tmp_path / "backups"

    exit_code = main(["backup", "--source", str(source), "--backup-dir", str(backup_dir), "--label", "signals"])
    assert exit_code == 0
    out = capsys.readouterr().out
    assert "OK backup=" in out

    backups = list(backup_dir.glob("signals-*.db"))
    assert len(backups) == 1

    exit_code = main(["verify", "--backup-path", str(backups[0])])
    assert exit_code == 0
    assert "OK integrity_check=ok" in capsys.readouterr().out

    exit_code = main(["list", "--backup-dir", str(backup_dir), "--prefix", "signals"])
    assert exit_code == 0
    assert str(backups[0]) in capsys.readouterr().out

    restore_dir = tmp_path / "restore"
    exit_code = main(["restore", "--backup-path", str(backups[0]), "--destination-dir", str(restore_dir)])
    assert exit_code == 0
    assert "OK restaurado en" in capsys.readouterr().out
    assert len(list(restore_dir.glob("*.db"))) == 1


def test_cli_backup_missing_source_reports_error(tmp_path, capsys):
    exit_code = main(["backup", "--source", str(tmp_path / "missing.db"), "--backup-dir", str(tmp_path / "backups")])
    assert exit_code == 2
    assert "ERROR" in capsys.readouterr().out


def test_cli_verify_reports_error_exit_code_for_corrupt_backup(tmp_path, capsys):
    fake = tmp_path / "broken.db"
    fake.write_bytes(b"not sqlite")
    exit_code = main(["verify", "--backup-path", str(fake)])
    assert exit_code == 2
    assert "ERROR" in capsys.readouterr().out


def test_backup_restore_preserves_real_migrations_and_outbox(tmp_path):
    """Fase 7 re-verification (section 5): uses the actual Fase 4 migration
    schema (app.repositories.migrations), not a simplified fixture, so
    'preservación del outbox' and 'migraciones' are checked against the
    real tables a live signals.db would have — signals, notification_outbox
    and the pending_setups/signal_events tables alongside them."""
    from app.repositories.migrations import SCHEMA_VERSION, apply_migrations

    source = tmp_path / "signals.db"
    conn = sqlite3.connect(str(source))
    try:
        version = apply_migrations(conn)
        assert version == SCHEMA_VERSION
        conn.execute(
            "INSERT INTO signals (signal_key, symbol, direction, timeframe, entry_price, "
            "stop_loss, take_profit, risk_distance, digits, created_at_utc, status) "
            "VALUES ('EURUSD:M15:BUY:2026-01-01T00:00:00+00:00', 'EURUSD', 'BUY', 'M15', "
            "'1.10000', '1.09500', '1.11000', '0.00500', 5, '2026-01-01T00:00:00+00:00', 'PENDING')"
        )
        signal_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO notification_outbox (event_key, signal_id, message_type, payload, "
            "next_attempt_at_utc, created_at_utc) VALUES "
            "('evt-1', ?, 'NEW_SIGNAL', '{}', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')",
            (signal_id,),
        )
        conn.commit()
    finally:
        conn.close()

    result = backup_database(source, tmp_path / "backups", label="signals")
    assert result.schema_version == SCHEMA_VERSION
    assert result.table_counts["signals"] == 1
    assert result.table_counts["notification_outbox"] == 1

    restored = restore_backup(result.path, tmp_path / "restore")
    conn = sqlite3.connect(str(restored))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert conn.execute("SELECT COUNT(*) FROM signals").fetchone()[0] == 1
        outbox_row = conn.execute(
            "SELECT event_key, signal_id, message_type FROM notification_outbox"
        ).fetchone()
        assert outbox_row == ("evt-1", signal_id, "NEW_SIGNAL")
    finally:
        conn.close()

    # The live source database must be completely untouched by any of this.
    conn = sqlite3.connect(str(source))
    try:
        assert conn.execute("SELECT COUNT(*) FROM notification_outbox").fetchone()[0] == 1
    finally:
        conn.close()
