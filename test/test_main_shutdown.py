"""Fase 3: ordered shutdown orchestration in main.py.

Simulates signal delivery by invoking the installed handler directly (exactly
how CPython itself calls a Python signal handler on the main thread — there is
no real OS-level signal involved, so this is safe to run in CI and does not
depend on platform signal-delivery quirks) instead of raising a real SIGINT,
which would be indistinguishable from an actual interrupted test run.

Fase 8 adds the second trigger exercised here: a stop-request file
(app/core/stop_request.StopRequest), the one shutdown signal guaranteed to
reach this loop when main.py runs as a Windows python.exe hosted by Wine on
Linux under systemd (see that module's docstring for why a real SIGTERM
cannot be relied on there). Every Fase 8 test below stays, on purpose, in
exactly the same no-real-SQLite/no-real-MT5/no-real-Telegram style as the
Fase 3 tests above it — including explicitly blanking
TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID whenever MONITORING_ENABLED is turned on,
because this repository's own (gitignored, developer-local) .env carries a
real bot token: a test that exercised the startup/shutdown Telegram notice
without blanking it first would send a real message.
"""

from __future__ import annotations

import asyncio
import signal
from typing import ClassVar

import pytest

import main as main_module


class FakeConnection:
    def __init__(self) -> None:
        self.shutdown_calls = 0

    async def shutdown(self) -> None:
        self.shutdown_calls += 1


class FakeDatabase:
    """Fase 4: stands in for app/repositories/database.Database so these
    tests never touch a real SQLite file."""

    def __init__(self) -> None:
        self.initialize_calls = 0
        self.close_calls = 0

    async def initialize(self) -> int:
        self.initialize_calls += 1
        return 1

    async def close(self) -> None:
        self.close_calls += 1


def _snapshot_handlers() -> dict[int, object]:
    names = ("SIGINT", "SIGTERM", "SIGBREAK")
    return {
        getattr(signal, name): signal.getsignal(getattr(signal, name))
        for name in names
        if hasattr(signal, name)
    }


def _restore_handlers(snapshot: dict[int, object]) -> None:
    for number, handler in snapshot.items():
        signal.signal(number, handler)


@pytest.mark.asyncio
async def test_run_cancels_the_scanner_and_shuts_down_mt5_on_sigint(monkeypatch):
    """Fase 5: monitoring is disabled here (and the file handler stubbed
    out) — this test is about signal/shutdown orchestration, not the
    heartbeat, which has its own dedicated tests and needs a real Database
    object, not this lightweight FakeDatabase."""
    monkeypatch.setattr(main_module.settings, "MONITORING_ENABLED", False)
    monkeypatch.setattr(main_module, "add_rotating_file_handler", lambda *a, **k: None)
    snapshot = _snapshot_handlers()
    fake_connection = FakeConnection()
    fake_database = FakeDatabase()
    original_get_connection = main_module.get_default_connection
    original_get_database = main_module.get_default_database
    original_run_scanner = main_module.run_scanner
    cancelled: list[bool] = []

    async def hanging_scanner() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    main_module.get_default_connection = lambda: fake_connection
    main_module.get_default_database = lambda: fake_database
    main_module.run_scanner = hanging_scanner
    try:
        task = asyncio.create_task(main_module._run())
        await asyncio.sleep(0)  # let _run install its signal handlers and start waiting
        handler = signal.getsignal(signal.SIGINT)
        handler(signal.SIGINT, None)  # emulate delivery without a real OS signal
        await asyncio.wait_for(task, timeout=2)
    finally:
        main_module.get_default_connection = original_get_connection
        main_module.get_default_database = original_get_database
        main_module.run_scanner = original_run_scanner
        _restore_handlers(snapshot)

    assert cancelled == [True]
    assert fake_connection.shutdown_calls == 1
    assert fake_database.initialize_calls == 1
    assert fake_database.close_calls == 1


@pytest.mark.asyncio
async def test_run_shuts_down_mt5_when_the_scanner_stops_on_its_own(monkeypatch):
    """A controlled stop (e.g. MT5ConfigurationError inside run_scanner
    returning instead of looping) must still release MT5 resources.
    Fase 5: monitoring disabled, same reasoning as the test above."""
    monkeypatch.setattr(main_module.settings, "MONITORING_ENABLED", False)
    monkeypatch.setattr(main_module, "add_rotating_file_handler", lambda *a, **k: None)
    snapshot = _snapshot_handlers()
    fake_connection = FakeConnection()
    fake_database = FakeDatabase()
    original_get_connection = main_module.get_default_connection
    original_get_database = main_module.get_default_database
    original_run_scanner = main_module.run_scanner

    async def finishing_scanner() -> None:
        return None

    main_module.get_default_connection = lambda: fake_connection
    main_module.get_default_database = lambda: fake_database
    main_module.run_scanner = finishing_scanner
    try:
        await asyncio.wait_for(main_module._run(), timeout=2)
    finally:
        main_module.get_default_connection = original_get_connection
        main_module.get_default_database = original_get_database
        main_module.run_scanner = original_run_scanner
        _restore_handlers(snapshot)

    assert fake_connection.shutdown_calls == 1
    assert fake_database.initialize_calls == 1
    assert fake_database.close_calls == 1


# --------------------------------------------------------------------------
# Fase 8: the stop-request-file trigger
# --------------------------------------------------------------------------

class FakeHeartbeatService:
    """Stands in for app.monitoring.heartbeat_service.HeartbeatService so
    these tests never touch real SQLite or real Telegram. Records the
    worker's status at the moment each tick() happened, which is exactly
    what proves (or disproves) that the final heartbeat was written while
    status was STOPPING (section 7: "heartbeat STOPPING") — the underlying
    persistence of that status is already covered by
    test_heartbeat_service.py (compute_self_status) and
    test_heartbeat_repository.py (upsert/get round-trip); this is about
    _run() actually reaching that call."""

    instances: ClassVar[list[FakeHeartbeatService]] = []

    def __init__(self, *_args, **_kwargs) -> None:
        self.tick_status_log: list[object] = []
        FakeHeartbeatService.instances.append(self)

    async def tick(self):
        self.tick_status_log.append(main_module.runtime_state.status)

    async def run_forever(self, _interval_seconds: float) -> None:
        await asyncio.Event().wait()


@pytest.mark.asyncio
async def test_run_stops_ordered_when_a_stop_request_file_appears(monkeypatch, tmp_path):
    """Section 7: 'apagado solicitado' via the file trigger, not a signal —
    must reach the exact same ordered-shutdown path as SIGINT (scanner
    cancelled, MT5 released, database closed)."""
    monkeypatch.setattr(main_module.settings, "MONITORING_ENABLED", False)
    monkeypatch.setattr(main_module, "add_rotating_file_handler", lambda *a, **k: None)
    stop_file = tmp_path / "ops_state" / "worker.stop"
    monkeypatch.setattr(main_module.settings, "STOP_REQUEST_FILE", str(stop_file))
    monkeypatch.setattr(main_module.settings, "STOP_REQUEST_POLL_SECONDS", 0.02)

    fake_connection = FakeConnection()
    fake_database = FakeDatabase()
    monkeypatch.setattr(main_module, "get_default_connection", lambda: fake_connection)
    monkeypatch.setattr(main_module, "get_default_database", lambda: fake_database)
    cancelled: list[bool] = []

    async def hanging_scanner() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    monkeypatch.setattr(main_module, "run_scanner", hanging_scanner)

    task = asyncio.create_task(main_module._run())
    await asyncio.sleep(0.1)  # let _run() clear/start polling before the file appears
    stop_file.parent.mkdir(parents=True, exist_ok=True)
    stop_file.touch()
    await asyncio.wait_for(task, timeout=5)

    assert cancelled == [True]
    assert fake_connection.shutdown_calls == 1
    assert fake_database.close_calls == 1
    assert main_module.runtime_state.status.value == "STOPPING"
    # Section 5: the request this run acted on must not survive it either —
    # a second start right after must not see a stale file (see the
    # dedicated restart test below for the end-to-end version of this).
    assert not stop_file.exists()


@pytest.mark.asyncio
async def test_run_ignores_a_residual_stop_request_file_left_by_a_previous_run(monkeypatch, tmp_path):
    """Section 5: 'no permitir solicitudes de parada residuales en nuevos
    arranques' — a file left over from a crash or an unconfirmed previous
    shutdown must never stop a fresh start immediately."""
    monkeypatch.setattr(main_module.settings, "MONITORING_ENABLED", False)
    monkeypatch.setattr(main_module, "add_rotating_file_handler", lambda *a, **k: None)
    stop_file = tmp_path / "ops_state" / "worker.stop"
    stop_file.parent.mkdir(parents=True)
    stop_file.touch()  # residual request from "before this start"
    monkeypatch.setattr(main_module.settings, "STOP_REQUEST_FILE", str(stop_file))
    monkeypatch.setattr(main_module.settings, "STOP_REQUEST_POLL_SECONDS", 0.02)

    fake_connection = FakeConnection()
    fake_database = FakeDatabase()
    monkeypatch.setattr(main_module, "get_default_connection", lambda: fake_connection)
    monkeypatch.setattr(main_module, "get_default_database", lambda: fake_database)
    snapshot = _snapshot_handlers()

    scan_iterations = 0

    async def hanging_scanner() -> None:
        nonlocal scan_iterations
        while True:
            scan_iterations += 1
            await asyncio.sleep(0.02)

    monkeypatch.setattr(main_module, "run_scanner", hanging_scanner)

    try:
        task = asyncio.create_task(main_module._run())
        # The residual file must have been cleared at startup, before the
        # watcher ever polled it: the scanner must still be running well
        # past several poll intervals.
        await asyncio.sleep(0.2)
        assert not task.done()
        assert scan_iterations > 0

        handler = signal.getsignal(signal.SIGINT)
        handler(signal.SIGINT, None)
        await asyncio.wait_for(task, timeout=5)
    finally:
        _restore_handlers(snapshot)

    assert fake_connection.shutdown_calls == 1
    assert fake_database.close_calls == 1


@pytest.mark.asyncio
async def test_run_restarts_cleanly_after_a_normal_stop_via_file(monkeypatch, tmp_path):
    """Section 7: 'reinicio después de una parada normal' — once a run has
    been stopped via the file trigger and cleaned it up, a fresh _run()
    call (simulating systemd Restart=/a fresh ExecStart) must start and
    keep running normally, not see a stale request."""
    monkeypatch.setattr(main_module.settings, "MONITORING_ENABLED", False)
    monkeypatch.setattr(main_module, "add_rotating_file_handler", lambda *a, **k: None)
    stop_file = tmp_path / "ops_state" / "worker.stop"
    monkeypatch.setattr(main_module.settings, "STOP_REQUEST_FILE", str(stop_file))
    monkeypatch.setattr(main_module.settings, "STOP_REQUEST_POLL_SECONDS", 0.02)
    monkeypatch.setattr(main_module, "get_default_connection", lambda: FakeConnection())
    monkeypatch.setattr(main_module, "get_default_database", lambda: FakeDatabase())

    async def hanging_scanner_first_run() -> None:
        # Must hang (not return on its own) so the run is actually stopped
        # by the file, not by the scanner finishing first — otherwise the
        # file created below would just land after _run() already exited.
        await asyncio.Event().wait()

    monkeypatch.setattr(main_module, "run_scanner", hanging_scanner_first_run)

    # --- First run: stopped via the file trigger --------------------------
    first_run = asyncio.create_task(main_module._run())
    await asyncio.sleep(0.1)
    stop_file.parent.mkdir(parents=True, exist_ok=True)
    stop_file.touch()
    await asyncio.wait_for(first_run, timeout=5)
    assert not stop_file.exists()

    # --- Second run: a fresh start right after -----------------------------
    scan_iterations = 0

    async def hanging_scanner() -> None:
        nonlocal scan_iterations
        while True:
            scan_iterations += 1
            await asyncio.sleep(0.02)

    monkeypatch.setattr(main_module, "run_scanner", hanging_scanner)
    snapshot = _snapshot_handlers()
    try:
        second_run = asyncio.create_task(main_module._run())
        await asyncio.sleep(0.2)
        assert not second_run.done()
        assert scan_iterations > 0  # proves the second start was never stopped immediately

        handler = signal.getsignal(signal.SIGINT)
        handler(signal.SIGINT, None)
        await asyncio.wait_for(second_run, timeout=5)
    finally:
        _restore_handlers(snapshot)


@pytest.mark.asyncio
async def test_run_writes_a_final_heartbeat_while_status_is_stopping_via_file(monkeypatch, tmp_path):
    """Section 7: 'heartbeat STOPPING' — with monitoring enabled, the stop
    file must still reach the exact same final-tick-before-cancel path the
    SIGINT/natural-stop tests already exercise (see the module docstring
    above for why Telegram is explicitly blanked here)."""
    FakeHeartbeatService.instances.clear()
    monkeypatch.setattr(main_module.settings, "MONITORING_ENABLED", True)
    monkeypatch.setattr(main_module.settings, "TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setattr(main_module.settings, "TELEGRAM_CHAT_ID", "")
    monkeypatch.setattr(main_module, "add_rotating_file_handler", lambda *a, **k: None)
    monkeypatch.setattr(main_module, "HeartbeatService", FakeHeartbeatService)
    stop_file = tmp_path / "ops_state" / "worker.stop"
    monkeypatch.setattr(main_module.settings, "STOP_REQUEST_FILE", str(stop_file))
    monkeypatch.setattr(main_module.settings, "STOP_REQUEST_POLL_SECONDS", 0.02)

    fake_connection = FakeConnection()
    fake_database = FakeDatabase()
    fake_database.path = tmp_path / "signals.db"  # DailySummaryService reads database.path
    monkeypatch.setattr(main_module, "get_default_connection", lambda: fake_connection)
    monkeypatch.setattr(main_module, "get_default_database", lambda: fake_database)

    async def hanging_scanner() -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(main_module, "run_scanner", hanging_scanner)

    task = asyncio.create_task(main_module._run())
    await asyncio.sleep(0.1)
    stop_file.parent.mkdir(parents=True, exist_ok=True)
    stop_file.touch()
    await asyncio.wait_for(task, timeout=5)

    assert fake_connection.shutdown_calls == 1
    assert fake_database.close_calls == 1
    # Exactly two HeartbeatService instances: the long-lived run_forever()
    # one, and the dedicated one main.py builds just for the final tick().
    assert len(FakeHeartbeatService.instances) == 2
    final_tick_statuses = [
        status for instance in FakeHeartbeatService.instances for status in instance.tick_status_log
    ]
    assert final_tick_statuses, "la última llamada a tick() nunca ocurrió"
    assert all(status.value == "STOPPING" for status in final_tick_statuses)
