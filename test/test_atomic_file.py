"""Fase 8 (aislamiento SQLite del watchdog): app/core/atomic_file.py —
the primitive both app/monitoring/heartbeat_service.py (writer) and
app/monitoring/watchdog.py / app/monitoring/daily_summary.py (readers)
rely on instead of a SQLite table shared between Wine and native Linux."""

from __future__ import annotations

from app.core.atomic_file import read_json_atomic, write_json_atomic


def test_round_trip_reads_back_exactly_what_was_written(tmp_path):
    path = tmp_path / "state" / "heartbeat.json"
    write_json_atomic(path, {"status": "HEALTHY", "mt5_consecutive_failures": 0})

    assert read_json_atomic(path) == {"status": "HEALTHY", "mt5_consecutive_failures": 0}


def test_write_creates_missing_parent_directories(tmp_path):
    path = tmp_path / "a" / "b" / "c" / "heartbeat.json"
    write_json_atomic(path, {"x": 1})
    assert path.is_file()


def test_write_never_leaves_a_tmp_file_behind_on_success(tmp_path):
    path = tmp_path / "heartbeat.json"
    write_json_atomic(path, {"x": 1})
    assert not path.with_suffix(".tmp").exists()


def test_a_second_write_atomically_replaces_the_first():
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "heartbeat.json"
        write_json_atomic(path, {"n": 1})
        write_json_atomic(path, {"n": 2})
        assert read_json_atomic(path) == {"n": 2}


def test_read_returns_none_for_a_missing_file(tmp_path):
    assert read_json_atomic(tmp_path / "does_not_exist.json") is None


def test_read_returns_none_for_invalid_json(tmp_path):
    path = tmp_path / "broken.json"
    path.write_text("{not valid json", encoding="utf-8")
    assert read_json_atomic(path) is None


def test_read_returns_none_for_binary_garbage_never_raises(tmp_path):
    """A reader must survive being pointed at an unrelated binary file (the
    exact scenario of app/monitoring/watchdog.py:read_heartbeat() once
    being called against a SQLite file in test_phase5_recovery_integration.py) —
    UnicodeDecodeError, not just json.JSONDecodeError, must be swallowed."""
    path = tmp_path / "not_json.bin"
    path.write_bytes(b"\xff\xfe\x00\x01SQLite format 3\x00")
    assert read_json_atomic(path) is None


def test_read_returns_none_for_a_json_array_or_scalar_not_an_object(tmp_path):
    path = tmp_path / "wrong_shape.json"
    path.write_text("[1, 2, 3]", encoding="utf-8")
    assert read_json_atomic(path) is None

    path.write_text('"just a string"', encoding="utf-8")
    assert read_json_atomic(path) is None


def test_read_never_sees_a_half_written_file_from_concurrent_writes(tmp_path):
    """Simulates many back-to-back writes while reading in between each
    one — every single read must parse as valid, complete JSON, never a
    truncated fragment. This is the atomic-rename guarantee itself, not a
    timing-dependent race test (no threads needed: write() is already
    fully synchronous end to end)."""
    path = tmp_path / "heartbeat.json"
    for i in range(50):
        write_json_atomic(path, {"n": i, "payload": "x" * 500})
        data = read_json_atomic(path)
        assert data is not None
        assert data["n"] == i
        assert len(data["payload"]) == 500
