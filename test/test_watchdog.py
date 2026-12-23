"""Fase 5, section 17/18: the watchdog's pure decision core — scenarios
A-J from the brief. No MT5, no real Telegram, no real sleeps: evaluate()
takes no I/O and apply_judgments() is driven against a fake AlertManager."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.monitoring import watchdog as watchdog_module
from app.monitoring.models import AlertSeverity
from app.monitoring.watchdog import (
    HEARTBEAT_KEY,
    MT5_CONNECTION_KEY,
    OUTBOX_KEY,
    SCANNER_PROGRESS_KEY,
    SQLITE_KEY,
    HeartbeatRow,
    _notify_systemd,
    apply_judgments,
    evaluate,
    main,
    read_heartbeat,
    write_daily_incident_count,
)


def _config(**overrides):
    base = {
        "HEARTBEAT_STALE_AFTER_SECONDS": 180, "WATCHDOG_STARTUP_GRACE_SECONDS": 300,
        "WATCHDOG_SHUTDOWN_GRACE_SECONDS": 60, "SCAN_INTERVAL_SECONDS": 60,
        "MT5_REQUEST_TIMEOUT_SECONDS": 10, "FOREX_PAIRS": ["EURUSD", "GBPUSD"],
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _heartbeat(**overrides) -> HeartbeatRow:
    base = {
        "recorded_at_utc": datetime(2026, 1, 1, 12, 0, tzinfo=UTC), "status": "HEALTHY",
        "last_cycle_started_at_utc": datetime(2026, 1, 1, 11, 59, tzinfo=UTC),
        "last_cycle_finished_at_utc": datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
        "mt5_connection_state": "CONNECTED", "mt5_consecutive_failures": 0,
        "sqlite_ok": True, "outbox_failed_count": 0,
    }
    base.update(overrides)
    return HeartbeatRow(**base)


class _FakeAlertManager:
    def __init__(self):
        self.raised: list[tuple] = []
        self.resolved: list[tuple] = []

    def raise_alert(self, key, component, severity, message):
        self.raised.append((key, component, severity))

    def resolve_alert(self, key, message):
        self.resolved.append((key,))


# --- Escenario A: funcionamiento normal ------------------------------------

def test_scenario_a_normal_operation_raises_no_alerts():
    now = datetime(2026, 1, 1, 12, 0, 30, tzinfo=UTC)
    judgments = evaluate(_heartbeat(), now, now - timedelta(minutes=10), _config())
    assert all(verdict is None for verdict in judgments.values())


# --- Escenario B: MT5 pierde conexión y entra en reconexión ----------------

def test_scenario_b_mt5_reconnecting_is_a_warning_not_critical():
    now = datetime(2026, 1, 1, 12, 0, 30, tzinfo=UTC)
    judgments = evaluate(_heartbeat(mt5_connection_state="RECONNECTING", mt5_consecutive_failures=2),
                          now, now - timedelta(minutes=10), _config())
    component, severity, _message = judgments[MT5_CONNECTION_KEY]
    assert component == "mt5"
    assert severity.value == "WARNING"
    assert judgments[HEARTBEAT_KEY] is None  # the worker itself is still alive and reporting


# --- Escenario C: MT5 recupera conexión ------------------------------------

def test_scenario_c_mt5_recovered_resolves_the_open_incident():
    now = datetime(2026, 1, 1, 12, 0, 30, tzinfo=UTC)
    config = _config()
    manager = _FakeAlertManager()
    apply_judgments(evaluate(_heartbeat(mt5_connection_state="RECONNECTING"), now,
                              now - timedelta(minutes=10), config), manager)
    apply_judgments(evaluate(_heartbeat(mt5_connection_state="CONNECTED"), now,
                              now - timedelta(minutes=10), config), manager)

    assert (MT5_CONNECTION_KEY, "mt5", AlertSeverity.WARNING) in manager.raised
    assert (MT5_CONNECTION_KEY,) in manager.resolved


# --- Escenario D: el worker deja de actualizar heartbeat -------------------

def test_scenario_d_stale_heartbeat_without_stopping_status_is_critical():
    now = datetime(2026, 1, 1, 12, 10, tzinfo=UTC)  # 10 minutes after the recorded heartbeat
    judgments = evaluate(_heartbeat(status="HEALTHY"), now, now - timedelta(hours=1), _config())
    component, severity, message = judgments[HEARTBEAT_KEY]
    assert component == "worker"
    assert severity.value == "CRITICAL"
    assert "obsoleto" in message


# --- Escenario E: el proceso termina inesperadamente (nunca escribió nada) -

def test_scenario_e_no_heartbeat_ever_past_startup_grace_is_critical():
    now = datetime(2026, 1, 1, 12, 20, tzinfo=UTC)
    started = now - timedelta(minutes=10)
    judgments = evaluate(None, now, started, _config(WATCHDOG_STARTUP_GRACE_SECONDS=300))
    component, severity, _message = judgments[HEARTBEAT_KEY]
    assert component == "worker" and severity.value == "CRITICAL"


def test_no_heartbeat_within_startup_grace_raises_nothing():
    now = datetime(2026, 1, 1, 12, 0, 30, tzinfo=UTC)
    started = now - timedelta(seconds=10)
    judgments = evaluate(None, now, started, _config(WATCHDOG_STARTUP_GRACE_SECONDS=300))
    assert judgments == {}


# --- Escenario F (bounded Telegram retries) is covered in
# test_telegram_alert_sender.py; AlertManager's own failure handling in
# test_alerts.py::test_a_failed_send_does_not_record_a_notification.


# --- Escenario G: SQLite con errores temporales ----------------------------

def test_scenario_g_sqlite_not_ok_is_critical_and_not_treated_as_healthy():
    now = datetime(2026, 1, 1, 12, 0, 30, tzinfo=UTC)
    judgments = evaluate(_heartbeat(sqlite_ok=False), now, now - timedelta(minutes=10), _config())
    component, severity, _message = judgments[SQLITE_KEY]
    assert component == "sqlite" and severity.value == "CRITICAL"


# --- Escenario H: mercado cerrado normalmente ------------------------------

def test_scenario_h_market_closed_does_not_fabricate_alerts():
    """Cycles keep completing (scan_once still runs every pair, just
    returns HOLD) and MT5 stays CONNECTED over a weekend close — evaluate()
    never looks at signal counts, so there is nothing to false-positive on."""
    now = datetime(2026, 1, 3, 12, 0, 30, tzinfo=UTC)  # a Saturday
    heartbeat = _heartbeat(
        recorded_at_utc=now - timedelta(seconds=10),
        last_cycle_started_at_utc=now - timedelta(seconds=20),
        last_cycle_finished_at_utc=now - timedelta(seconds=10),
    )
    judgments = evaluate(heartbeat, now, now - timedelta(hours=10), _config())
    assert all(verdict is None for verdict in judgments.values())


# --- Escenario I: reinicio del watchdog durante un incidente --------------
# Covered end-to-end in test_alerts.py (a second AlertManager instance
# against the same repository must not resend within cooldown) — the same
# guarantee this module relies on via apply_judgments().


# --- Escenario J: apagado ordenado -----------------------------------------

def test_scenario_j_stopping_status_within_shutdown_grace_raises_nothing():
    now = datetime(2026, 1, 1, 12, 5, tzinfo=UTC)  # 5 minutes after a stale-but-STOPPING heartbeat
    heartbeat = _heartbeat(status="STOPPING", recorded_at_utc=now - timedelta(minutes=5))
    judgments = evaluate(heartbeat, now, now - timedelta(hours=1),
                          _config(HEARTBEAT_STALE_AFTER_SECONDS=60, WATCHDOG_SHUTDOWN_GRACE_SECONDS=600))
    assert judgments[HEARTBEAT_KEY] is None


def test_stopping_status_past_the_shutdown_grace_is_still_flagged():
    now = datetime(2026, 1, 1, 13, 0, tzinfo=UTC)  # far beyond any reasonable shutdown
    heartbeat = _heartbeat(status="STOPPING", recorded_at_utc=now - timedelta(hours=1))
    judgments = evaluate(heartbeat, now, now - timedelta(hours=2),
                          _config(HEARTBEAT_STALE_AFTER_SECONDS=60, WATCHDOG_SHUTDOWN_GRACE_SECONDS=60))
    assert judgments[HEARTBEAT_KEY] is not None


# --- Fase 8: reinicio del VPS vs. reinicio aislado del watchdog -----------
#
# Bug corregido: un reinicio completo del VPS arranca el worker y el
# watchdog casi al mismo tiempo, pero la fila `heartbeats` sigue siendo la
# que escribió la corrida ANTERIOR — su antigüedad por sí sola ya puede
# superar HEARTBEAT_STALE_AFTER_SECONDS (el VPS estuvo apagado, o el
# arranque tardó), y antes de esta fase eso se leía como "el worker ya
# falló", generando una alerta falsa en cada reinicio normal.

def test_vps_reboot_with_a_pre_existing_stale_heartbeat_raises_nothing_during_grace():
    """Reinicio normal del VPS con heartbeat anterior: la fila es de la
    corrida previa (su timestamp antecede al arranque de este watchdog) y
    está obsoleta por sí sola, pero seguimos dentro de
    WATCHDOG_STARTUP_GRACE_SECONDS — debe tratarse igual que 'aún no hay
    heartbeat', no como un fallo."""
    watchdog_started_at = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    now = watchdog_started_at + timedelta(seconds=5)  # watchdog's very first check
    stale_previous_run = _heartbeat(
        status="HEALTHY", recorded_at_utc=watchdog_started_at - timedelta(minutes=10),
    )
    judgments = evaluate(stale_previous_run, now, watchdog_started_at,
                          _config(WATCHDOG_STARTUP_GRACE_SECONDS=300))
    assert judgments == {}


def test_new_instance_first_ever_heartbeat_then_reported_healthy():
    """Primer heartbeat de una instancia nueva: sin ninguna fila todavía
    (instalación nueva) dentro de la gracia no genera nada; en cuanto el
    worker escribe su primer heartbeat real, se evalúa como saludable de
    inmediato, sin esperar el resto de la ventana de gracia."""
    watchdog_started_at = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    config = _config(WATCHDOG_STARTUP_GRACE_SECONDS=300)

    still_initializing = watchdog_started_at + timedelta(seconds=5)
    assert evaluate(None, still_initializing, watchdog_started_at, config) == {}

    first_heartbeat_at = watchdog_started_at + timedelta(seconds=20)
    first_heartbeat = _heartbeat(recorded_at_utc=first_heartbeat_at, last_cycle_started_at_utc=None)
    judgments = evaluate(first_heartbeat, first_heartbeat_at + timedelta(seconds=1),
                          watchdog_started_at, config)
    assert judgments[HEARTBEAT_KEY] is None


def test_worker_that_never_starts_is_flagged_once_the_grace_window_elapses():
    """Worker que nunca llega a iniciar: la fila sigue siendo la de la
    corrida anterior (pre-existente) y la ventana de gracia ya se agotó sin
    que apareciera ningún heartbeat nuevo — debe alertar, nunca quedar
    suprimido indefinidamente (sección 5)."""
    watchdog_started_at = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    config = _config(WATCHDOG_STARTUP_GRACE_SECONDS=300, HEARTBEAT_STALE_AFTER_SECONDS=180)
    now = watchdog_started_at + timedelta(seconds=301)  # just past the grace window
    still_the_old_row = _heartbeat(
        status="HEALTHY", recorded_at_utc=watchdog_started_at - timedelta(minutes=10),
    )
    judgments = evaluate(still_the_old_row, now, watchdog_started_at, config)
    component, severity, message = judgments[HEARTBEAT_KEY]
    assert component == "worker" and severity.value == "CRITICAL"
    assert "obsoleto" in message


def test_real_failure_after_a_healthy_post_reboot_heartbeat_is_never_suppressed():
    """Fallo real después del arranque: el worker SÍ llegó a escribir un
    heartbeat fresco tras el reinicio (demostró que arrancó bien dentro de
    la gracia) y luego se detiene de verdad — como esa fila ya no antecede
    al arranque del watchdog, no hay gracia que aplicar: debe alertar en
    cuanto se vuelve obsoleta, sin esperar a que termine la ventana."""
    watchdog_started_at = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    config = _config(WATCHDOG_STARTUP_GRACE_SECONDS=300, HEARTBEAT_STALE_AFTER_SECONDS=180)

    # Arrancó bien, 10s después del watchdog.
    post_reboot_recorded_at = watchdog_started_at + timedelta(seconds=10)
    post_reboot_heartbeat = _heartbeat(status="HEALTHY", recorded_at_utc=post_reboot_recorded_at)
    # Aún dentro de la ventana de gracia nominal medida desde el arranque
    # del watchdog (210s <= 300s), pero el worker lleva 200s sin escribir
    # nada nuevo desde SU propio último heartbeat — una caída real tras un
    # arranque exitoso, no un arranque lento: no debe suprimirse.
    now = post_reboot_recorded_at + timedelta(seconds=200)
    judgments = evaluate(post_reboot_heartbeat, now, watchdog_started_at, config)
    component, severity, _message = judgments[HEARTBEAT_KEY]
    assert component == "worker" and severity.value == "CRITICAL"


def test_an_isolated_watchdog_restart_with_a_healthy_worker_raises_nothing():
    """Reinicio aislado del watchdog: el worker nunca dejó de escribir
    heartbeats (el VPS sigue arriba); solo el proceso watchdog se
    reinició. Su primera revisión debe reportar inmediatamente que todo
    está bien, no tratarlo como un arranque que necesita esperar."""
    watchdog_started_at = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    now = watchdog_started_at + timedelta(seconds=2)  # watchdog's very first check
    # The worker's own heartbeat loop kept running independently and wrote
    # this moments before the watchdog itself restarted.
    fresh_heartbeat = _heartbeat(status="HEALTHY", recorded_at_utc=watchdog_started_at - timedelta(seconds=5))
    judgments = evaluate(fresh_heartbeat, now, watchdog_started_at, _config(WATCHDOG_STARTUP_GRACE_SECONDS=300))
    assert all(verdict is None for verdict in judgments.values())


def test_incident_raised_after_grace_expires_is_resolved_once_the_worker_recovers():
    """Recuperación y resolución del incidente: la alerta que
    'worker que nunca llega a iniciar' generó se resuelve en cuanto, más
    tarde, el worker finalmente escribe un heartbeat sano."""
    watchdog_started_at = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    config = _config(WATCHDOG_STARTUP_GRACE_SECONDS=300, HEARTBEAT_STALE_AFTER_SECONDS=180)
    manager = _FakeAlertManager()
    old_row = _heartbeat(status="HEALTHY", recorded_at_utc=watchdog_started_at - timedelta(minutes=10))

    past_grace = watchdog_started_at + timedelta(seconds=301)
    apply_judgments(evaluate(old_row, past_grace, watchdog_started_at, config), manager)
    assert (HEARTBEAT_KEY, "worker", AlertSeverity.CRITICAL) in manager.raised

    recovered_at = past_grace + timedelta(seconds=30)
    recovered_heartbeat = _heartbeat(status="HEALTHY", recorded_at_utc=recovered_at)
    apply_judgments(evaluate(recovered_heartbeat, recovered_at + timedelta(seconds=1),
                              watchdog_started_at, config), manager)
    assert (HEARTBEAT_KEY,) in manager.resolved


# --- Progreso del scanner ---------------------------------------------------

def test_scanner_stuck_cycle_is_flagged_once_past_the_generous_threshold():
    now = datetime(2026, 1, 1, 14, 0, tzinfo=UTC)
    heartbeat = _heartbeat(
        last_cycle_started_at_utc=now - timedelta(hours=1),
        last_cycle_finished_at_utc=now - timedelta(hours=2),  # older than the current start
        recorded_at_utc=now - timedelta(seconds=5),
    )
    judgments = evaluate(heartbeat, now, now - timedelta(hours=3), _config())
    component, severity, message = judgments[SCANNER_PROGRESS_KEY]
    assert component == "scanner" and severity.value == "CRITICAL"
    assert "Fase 3" in message


def test_scanner_cycle_still_within_a_legitimate_processing_window_is_fine():
    now = datetime(2026, 1, 1, 12, 0, 5, tzinfo=UTC)
    heartbeat = _heartbeat(last_cycle_started_at_utc=now - timedelta(seconds=5),
                            last_cycle_finished_at_utc=None, recorded_at_utc=now)
    judgments = evaluate(heartbeat, now, now - timedelta(minutes=10), _config())
    assert judgments[SCANNER_PROGRESS_KEY] is None


# --- Outbox ------------------------------------------------------------------

def test_outbox_with_several_failed_notifications_is_a_warning():
    now = datetime(2026, 1, 1, 12, 0, 30, tzinfo=UTC)
    judgments = evaluate(_heartbeat(outbox_failed_count=5), now, now - timedelta(minutes=10), _config())
    component, severity, _message = judgments[OUTBOX_KEY]
    assert component == "outbox" and severity.value == "WARNING"


def test_outbox_with_a_couple_of_failures_is_not_yet_alerted():
    now = datetime(2026, 1, 1, 12, 0, 30, tzinfo=UTC)
    judgments = evaluate(_heartbeat(outbox_failed_count=1), now, now - timedelta(minutes=10), _config())
    assert judgments[OUTBOX_KEY] is None


# --- read_heartbeat (Fase 8: JSON file, no SQLite) --------------------------
#
# Replaces the earlier SQLite-backed tests (Fase 5) now that
# app.monitoring.watchdog never opens a connection to signals.db at all —
# see app/core/atomic_file.py and the "Aislamiento SQLite del watchdog"
# section of deploy/linux/README.md.

def test_read_heartbeat_returns_none_for_a_missing_file(tmp_path):
    assert read_heartbeat(tmp_path / "does_not_exist.json") is None


def test_read_heartbeat_returns_none_for_invalid_json(tmp_path):
    path = tmp_path / "heartbeat.json"
    path.write_text("{not valid json", encoding="utf-8")
    assert read_heartbeat(path) is None


def test_read_heartbeat_returns_none_for_a_missing_required_field(tmp_path):
    from app.core.atomic_file import write_json_atomic

    path = tmp_path / "heartbeat.json"
    write_json_atomic(path, {"status": "HEALTHY"})  # missing recorded_at_utc
    assert read_heartbeat(path) is None


def test_read_heartbeat_reads_back_a_real_atomic_write(tmp_path):
    from app.core.atomic_file import write_json_atomic

    path = tmp_path / "heartbeat.json"
    write_json_atomic(path, {
        "recorded_at_utc": "2026-01-01T00:00:00+00:00", "status": "DEGRADED",
        "last_cycle_started_at_utc": None, "last_cycle_finished_at_utc": None,
        "mt5_connection_state": "RECONNECTING", "mt5_consecutive_failures": 2,
        "sqlite_ok": True, "outbox_failed_count": 0,
    })

    row = read_heartbeat(path)

    assert row is not None
    assert row.status == "DEGRADED"
    assert row.mt5_connection_state == "RECONNECTING"
    assert row.mt5_consecutive_failures == 2


@pytest.mark.asyncio
async def test_read_heartbeat_reads_back_what_heartbeat_service_actually_publishes(tmp_path):
    """End-to-end: app/monitoring/heartbeat_service.py's own tick() ->
    app/monitoring/watchdog.py's own read_heartbeat(), with no SQLite in
    between — the real production round trip, not a hand-built payload."""
    from app.monitoring.heartbeat_service import HeartbeatService
    from app.monitoring.worker_state import WorkerRuntimeState
    from app.repositories.database import Database

    heartbeat_file = tmp_path / "ops_state" / "watchdog_heartbeat.json"
    database = Database(tmp_path / "s.db")
    state = WorkerRuntimeState(instance_id="abc", started_at_utc=datetime(2026, 1, 1, tzinfo=UTC))
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    state.cycle_started(now)
    state.cycle_finished(now, success=True)
    service = HeartbeatService(database, state, heartbeat_file=heartbeat_file, clock=lambda: now)

    await service.tick()
    await database.close()

    row = read_heartbeat(heartbeat_file)
    assert row is not None
    assert row.recorded_at_utc == now
    assert row.status == "HEALTHY"
    assert row.last_cycle_started_at_utc == now
    assert row.outbox_failed_count == 0


@pytest.mark.asyncio
async def test_heartbeat_service_without_heartbeat_file_configured_writes_nothing(tmp_path):
    """Backward compatibility: every caller that doesn't pass
    heartbeat_file= (every pre-Fase-8 test, and any future one that
    doesn't care) must see no new file appear — this is strictly additive."""
    from app.monitoring.heartbeat_service import HeartbeatService
    from app.monitoring.worker_state import WorkerRuntimeState
    from app.repositories.database import Database

    database = Database(tmp_path / "s.db")
    state = WorkerRuntimeState(instance_id="abc", started_at_utc=datetime(2026, 1, 1, tzinfo=UTC))
    service = HeartbeatService(database, state, clock=lambda: datetime(2026, 1, 1, tzinfo=UTC))

    await service.tick()
    await database.close()

    assert list(tmp_path.glob("*.json")) == []


# --- write_daily_incident_count (Fase 8: counter exchange without shared
# SQLite between Wine and native Linux) -------------------------------------

def test_write_daily_incident_count_publishes_zero_with_no_open_incidents(tmp_path):
    import json

    from app.monitoring.alerts import AlertRepository

    repo = AlertRepository(tmp_path / "alerts.db")
    path = tmp_path / "daily_incidents.json"
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

    write_daily_incident_count(repo, path, clock=lambda: now)

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data == {"date_utc": "2026-01-01", "critical_incidents": 0}
    repo.close()


def test_write_daily_incident_count_reflects_open_critical_incidents_today():
    import json
    import tempfile
    from pathlib import Path

    from app.monitoring.alerts import AlertManager, AlertRepository

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        repo = AlertRepository(tmp / "alerts.db")
        manager = AlertManager(repo, lambda _text: True, _config(), clock=lambda: now)
        manager.raise_alert("heartbeat", "worker", AlertSeverity.CRITICAL, "worker down")
        manager.raise_alert("sqlite", "sqlite", AlertSeverity.CRITICAL, "sqlite error")
        manager.raise_alert("mt5_connection", "mt5", AlertSeverity.WARNING, "degraded")  # not CRITICAL

        write_daily_incident_count(repo, tmp / "daily_incidents.json", clock=lambda: now)

        data = json.loads((tmp / "daily_incidents.json").read_text(encoding="utf-8"))
        assert data == {"date_utc": "2026-01-01", "critical_incidents": 2}
        repo.close()


def _patch_watchdog_paths(monkeypatch, tmp_path) -> None:
    """Every main()-level test needs its own disposable, isolated set of
    paths — Fase 8 (aislamiento SQLite): AlertRepository now creates its
    own private schema on open (no migrations fixture needed any more),
    and the heartbeat file is allowed to simply not exist yet (the same
    "no heartbeat yet" state the startup grace period already handles).
    None of this must ever touch the real data/signals.db."""
    monkeypatch.setattr(watchdog_module.settings, "WATCHDOG_HEARTBEAT_FILE",
                         str(tmp_path / "watchdog_heartbeat.json"))
    monkeypatch.setattr(watchdog_module.settings, "WATCHDOG_ALERTS_DATABASE_PATH",
                         str(tmp_path / "watchdog_alerts.db"))
    monkeypatch.setattr(watchdog_module.settings, "WATCHDOG_DAILY_INCIDENTS_FILE",
                         str(tmp_path / "watchdog_daily_incidents.json"))
    monkeypatch.setattr(watchdog_module.settings, "TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setattr(watchdog_module.settings, "TELEGRAM_CHAT_ID", "")
    monkeypatch.setattr(watchdog_module, "add_rotating_file_handler", lambda *a, **k: None)


# --- main() CLI entry point -------------------------------------------------

def test_main_runs_a_single_check_cycle_and_exits_cleanly(tmp_path, monkeypatch):
    """python -m app.monitoring.watchdog --once: must run, log, and return
    without touching real MT5, real Telegram, or the production database."""
    _patch_watchdog_paths(monkeypatch, tmp_path)

    exit_code = main(["--once"])

    assert exit_code == 0


def test_main_once_writes_the_daily_incident_counter_file(tmp_path, monkeypatch):
    """Fase 8: a fresh, incident-free run still publishes the counter file
    (0 critical incidents today) — app/monitoring/daily_summary.py depends
    on this file existing with today's date to ever report anything other
    than 'N/D'."""
    import json

    _patch_watchdog_paths(monkeypatch, tmp_path)

    exit_code = main(["--once"])

    assert exit_code == 0
    counter_path = tmp_path / "watchdog_daily_incidents.json"
    assert counter_path.is_file()
    data = json.loads(counter_path.read_text(encoding="utf-8"))
    assert data["critical_incidents"] == 0
    assert data["date_utc"] == datetime.now(UTC).date().isoformat()


# --- PR #12: resiliencia del bucle + sd_notify ------------------------------
#
# Reproduce, a nivel de pruebas, la corrección del incidente de Contabo
# (trading-watchdog.service "active (running)" con WCHAN=pipe_read durante
# >18h sin heartbeats nuevos): un ciclo que falla no debe poder tumbar el
# proceso, y systemd debe recibir una señal de vida real (no solo "el
# proceso existe") en cada vuelta que de verdad termina.

def test_notify_systemd_is_a_no_op_without_notify_socket(monkeypatch):
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    _notify_systemd("WATCHDOG=1")  # must not raise


def test_notify_systemd_sends_a_real_datagram_when_notify_socket_is_set(tmp_path, monkeypatch):
    """CI runs this suite on windows-latest (see .github/workflows/ci.yml),
    where AF_UNIX SOCK_DGRAM support is inconsistent across builds — this
    is a platform-capability gap, not a logic bug, so it is skipped rather
    than failed when the real target (a Linux systemd host) isn't the one
    running it."""
    import socket

    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("AF_UNIX no disponible en esta plataforma")

    socket_path = str(tmp_path / "notify.sock")
    try:
        server = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        server.bind(socket_path)
    except OSError as exc:
        pytest.skip(f"AF_UNIX SOCK_DGRAM no soportado en esta plataforma: {exc}")
    server.settimeout(2.0)
    try:
        monkeypatch.setenv("NOTIFY_SOCKET", socket_path)
        _notify_systemd("WATCHDOG=1")
        received, _ = server.recvfrom(1024)
        assert received == b"WATCHDOG=1"
    finally:
        server.close()


def test_notify_systemd_swallows_errors_against_a_nonexistent_socket(tmp_path, monkeypatch):
    """A stale/wrong NOTIFY_SOCKET must never crash the watchdog loop."""
    monkeypatch.setenv("NOTIFY_SOCKET", str(tmp_path / "does_not_exist.sock"))
    _notify_systemd("WATCHDOG=1")  # must not raise


def test_main_once_sends_ready_and_watchdog_pings(tmp_path, monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(watchdog_module, "_notify_systemd", sent.append)
    _patch_watchdog_paths(monkeypatch, tmp_path)

    exit_code = main(["--once"])

    assert exit_code == 0
    assert sent == ["READY=1", "WATCHDOG=1"]


def test_main_once_survives_an_exception_inside_the_check_cycle(tmp_path, monkeypatch, caplog):
    """The one component meant to notice everything else failing must not
    itself die from an unexpected error in a single check cycle — that
    would silently leave nothing watching the worker at all."""
    monkeypatch.setattr(watchdog_module, "_notify_systemd", lambda *_: None)
    _patch_watchdog_paths(monkeypatch, tmp_path)

    import sqlite3

    def _boom(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(watchdog_module, "run_check_cycle", _boom)

    with caplog.at_level("ERROR", logger="forex_signal_watchdog"):
        exit_code = main(["--once"])

    assert exit_code == 0
    assert "fallo inesperado en el ciclo de verificación" in caplog.text


def test_main_loop_pings_watchdog_again_after_a_failed_cycle(tmp_path, monkeypatch):
    """Even a handled failure must still count as 'the loop is alive, not
    frozen' — only a genuinely stuck iteration (no I/O in _notify_systemd
    itself) may ever skip this ping."""
    sent: list[str] = []
    monkeypatch.setattr(watchdog_module, "_notify_systemd", sent.append)
    _patch_watchdog_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(
        watchdog_module, "run_check_cycle",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
    )

    exit_code = main(["--once"])

    assert exit_code == 0
    assert sent == ["READY=1", "WATCHDOG=1"]


def test_main_once_survives_a_failure_publishing_the_daily_incident_counter(tmp_path, monkeypatch):
    """Fase 8: a failure writing WATCHDOG_DAILY_INCIDENTS_FILE must never
    take down the main loop, and must never be reported as if the check
    cycle itself (judgments) had failed — the two try/excepts in main()
    are independent on purpose."""
    sent: list[str] = []
    monkeypatch.setattr(watchdog_module, "_notify_systemd", sent.append)
    _patch_watchdog_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(
        watchdog_module, "write_daily_incident_count",
        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")),
    )

    exit_code = main(["--once"])

    assert exit_code == 0
    assert sent == ["READY=1", "WATCHDOG=1"]
