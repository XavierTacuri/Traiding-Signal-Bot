"""Fase 8: unit tests for app/core/stop_request.StopRequest.

Isolated from main.py's own orchestration (see test/test_main_shutdown.py
for the integration-level tests of the full stop_event wiring) — this file
only checks the sentinel file's own contract: clear/request/is_requested,
idempotency, and that a missing parent directory never raises.
"""

from __future__ import annotations

from pathlib import Path

from app.core.stop_request import StopRequest


def test_is_requested_is_false_when_the_file_does_not_exist(tmp_path):
    stop_request = StopRequest(tmp_path / "worker.stop")
    assert stop_request.is_requested() is False


def test_request_creates_the_file_and_is_requested_becomes_true(tmp_path):
    stop_request = StopRequest(tmp_path / "worker.stop")
    stop_request.request()
    assert stop_request.path.is_file()
    assert stop_request.is_requested() is True


def test_request_creates_missing_parent_directories(tmp_path):
    nested_path = tmp_path / "ops_state" / "nested" / "worker.stop"
    stop_request = StopRequest(nested_path)
    stop_request.request()
    assert nested_path.is_file()


def test_request_is_idempotent(tmp_path):
    """Section 7: 'idempotencia de la solicitud' — a retried ExecStop
    invocation (or any other repeated caller) must never raise or change
    observable behaviour beyond the file already existing."""
    stop_request = StopRequest(tmp_path / "worker.stop")
    stop_request.request()
    first_mtime = stop_request.path.stat().st_mtime_ns
    stop_request.request()
    stop_request.request()
    assert stop_request.is_requested() is True
    # touch(exist_ok=True) only refreshes mtime; the identity of the file
    # (and the fact nothing raised) is what idempotency guarantees here.
    assert stop_request.path.stat().st_mtime_ns >= first_mtime


def test_clear_removes_an_existing_request(tmp_path):
    stop_request = StopRequest(tmp_path / "worker.stop")
    stop_request.request()
    stop_request.clear()
    assert stop_request.is_requested() is False


def test_clear_is_a_noop_when_no_request_exists(tmp_path):
    """Section 5: must never raise for a fresh start with nothing to
    clear — this is exactly the call main.py makes on every startup."""
    stop_request = StopRequest(tmp_path / "does" / "not" / "exist.stop")
    stop_request.clear()  # must not raise
    assert stop_request.is_requested() is False


def test_path_accepts_a_plain_string():
    stop_request = StopRequest("ops_state/worker.stop")
    assert stop_request.path == Path("ops_state/worker.stop")
