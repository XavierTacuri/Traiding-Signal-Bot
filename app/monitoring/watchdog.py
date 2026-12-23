"""Fase 5, sections 7-10: standalone watchdog process.

Run as its own OS process, separate from the worker:

    python -m app.monitoring.watchdog

It never imports MetaTrader5 or app.services.mt5_connection, never opens a
connection to the broker, and never shares an event loop, thread or SQLite
connection object with the worker (section 9: "no realizar consultas
adicionales a MT5 desde el watchdog externo" / "no crear dos procesos que
intenten controlar simultáneamente la misma sesión MT5"). This is what lets
it be started, tested and reasoned about without MT5 or a live worker at all.

Fase 8 (aislamiento SQLite del watchdog): it no longer opens any SQLite
connection against ``signals.db`` either. It reads the small JSON snapshot
app/monitoring/heartbeat_service.py publishes atomically
(``settings.WATCHDOG_HEARTBEAT_FILE``), and keeps its own alert-dedup
bookkeeping in a private SQLite file (``settings.WATCHDOG_ALERTS_DATABASE_
PATH``) touched by no other process — removing, by construction, the
cross-VFS WAL/SHM locking risk between a Wine-hosted writer and a native
Linux reader that PR #12's compatibility audit left unresolved.

``evaluate()`` is the pure decision core (no I/O, no sleep) so tests can
drive every scenario in section 18 directly; ``main()`` is the thin loop
that calls it on a timer and turns its verdicts into
``AlertManager.raise_alert``/``resolve_alert`` calls.
"""

from __future__ import annotations

import argparse
import logging
import os
import socket
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.atomic_file import read_json_atomic, write_json_atomic
from app.core.config import Settings, settings
from app.core.logger import add_rotating_file_handler
from app.monitoring.alerts import AlertManager, AlertRepository
from app.monitoring.models import AlertSeverity, WorkerStatus
from app.monitoring.telegram_alert_sender import send_alert

logger = logging.getLogger("forex_signal_watchdog")
_CONSOLE_HANDLER_MARKER = "_forex_signal_watchdog_console_handler"

# Fixed, small set of monitored conditions (section 13: avoid unbounded/
# high-cardinality incident keys) — alert_incidents never grows past this.
HEARTBEAT_KEY = "heartbeat"
SCANNER_PROGRESS_KEY = "scanner_progress"
MT5_CONNECTION_KEY = "mt5_connection"
SQLITE_KEY = "sqlite"
OUTBOX_KEY = "outbox"

_OUTBOX_FAILED_ALERT_THRESHOLD = 3


def _notify_systemd(message: str) -> None:
    """Best-effort ``sd_notify`` ping over the ``NOTIFY_SOCKET`` systemd
    hands the unit via the environment — no ``python-systemd``/``sdnotify``
    dependency needed, it is a plain datagram over an abstract or filesystem
    AF_UNIX socket. A no-op outside systemd (``NOTIFY_SOCKET`` unset, e.g.
    every test and local run) and on any socket error: this side-channel
    exists to let ``WatchdogSec=`` catch a genuinely frozen loop (see
    deploy/linux/trading-watchdog.service.template) and must never itself
    become a second way for the watchdog to fail or block.
    """
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):  # Linux abstract-namespace socket
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(message.encode(), address)
    except (OSError, AttributeError):
        # AttributeError: a platform/build with no socket.AF_UNIX at all
        # (NOTIFY_SOCKET is only ever set by systemd on Linux in practice,
        # but this function must still never be the thing that crashes the
        # watchdog loop if that assumption is ever wrong).
        pass


@dataclass(slots=True)
class HeartbeatRow:
    recorded_at_utc: datetime
    status: str
    last_cycle_started_at_utc: datetime | None
    last_cycle_finished_at_utc: datetime | None
    mt5_connection_state: str | None
    mt5_consecutive_failures: int
    sqlite_ok: bool
    outbox_failed_count: int


def read_heartbeat(path: str | Path) -> HeartbeatRow | None:
    """Reads the small JSON snapshot app/monitoring/heartbeat_service.py
    publishes atomically (Fase 8: replaces the earlier SQLite-backed
    ``SELECT ... FROM heartbeats``, removing the watchdog's only remaining
    connection to the file the Wine-hosted worker writes). Returns ``None``
    for a missing file, invalid JSON, or any shape that doesn't parse
    cleanly — every caller already treats that the same as "no heartbeat
    yet", which app/monitoring/watchdog.py's startup grace period already
    handles; this never raises for a worker that simply hasn't started, or
    hasn't completed its first tick, yet.
    """
    data = read_json_atomic(path)
    if data is None:
        return None

    def parse(value: object) -> datetime | None:
        return datetime.fromisoformat(value) if isinstance(value, str) else None

    try:
        return HeartbeatRow(
            recorded_at_utc=datetime.fromisoformat(data["recorded_at_utc"]), status=data["status"],
            last_cycle_started_at_utc=parse(data.get("last_cycle_started_at_utc")),
            last_cycle_finished_at_utc=parse(data.get("last_cycle_finished_at_utc")),
            mt5_connection_state=data.get("mt5_connection_state"),
            mt5_consecutive_failures=int(data.get("mt5_consecutive_failures", 0)),
            sqlite_ok=bool(data.get("sqlite_ok", True)),
            outbox_failed_count=int(data.get("outbox_failed_count", 0)),
        )
    except (KeyError, TypeError, ValueError):
        logger.warning("watchdog | %s tiene una forma inesperada; se trata como ausente", path)
        return None


Judgment = tuple[str, AlertSeverity, str] | None


def evaluate(
    heartbeat: HeartbeatRow | None, now: datetime, watchdog_started_at: datetime, config: Settings,
) -> dict[str, Judgment]:
    """Pure: no I/O, no sleep. A key mapped to ``None`` means "currently
    fine" (the caller resolves any open incident for it); a key mapped to a
    (component, severity, message) tuple means "raise/keep this alert". A
    key simply absent from the result means "cannot be judged this pass"
    (e.g. every signal but heartbeat-presence, while no heartbeat exists at
    all) and the caller must leave whatever incident state it had alone.
    """
    if heartbeat is None:
        since_start = (now - watchdog_started_at).total_seconds()
        if since_start > config.WATCHDOG_STARTUP_GRACE_SECONDS:
            return {HEARTBEAT_KEY: (
                "worker", AlertSeverity.CRITICAL,
                ("No se ha recibido ningún heartbeat del worker desde que el watchdog "
                 "arrancó; el proceso puede no haber iniciado o haber fallado antes de "
                 "escribir el primer heartbeat."),
            )}
        return {}  # still within startup grace — e.g. MT5 is still initializing

    judgments: dict[str, Judgment] = {}
    age = (now - heartbeat.recorded_at_utc).total_seconds()
    if age > config.HEARTBEAT_STALE_AFTER_SECONDS:
        # Fase 8: a VPS reboot restarts the worker AND the watchdog at
        # roughly the same time, but the ``heartbeats`` row is whatever the
        # PREVIOUS run last wrote — by the time this new watchdog instance
        # runs its first check, that row's age alone can already exceed
        # HEARTBEAT_STALE_AFTER_SECONDS (the VPS was down, or boot simply
        # took a while), which a bare staleness check would misread as the
        # new worker already having failed. The fix is the same grace this
        # function already gives a brand-new install with no row at all
        # (the ``heartbeat is None`` branch above): if this row predates
        # this watchdog instance's own startup — i.e. it describes a
        # previous process generation, not this one — give the new worker
        # up to WATCHDOG_STARTUP_GRACE_SECONDS to write its own fresh
        # heartbeat before judging it. This is bounded, not a standing
        # exemption: once a fresh heartbeat exists (recorded after this
        # watchdog started), age is small and this branch is never
        # reached again; if the grace window elapses with no fresh
        # heartbeat, evaluation falls straight through to the normal
        # critical alert below (section 5: never hide a worker that
        # genuinely never starts, or that fails once the VPS is already
        # up and the watchdog has already seen it healthy).
        heartbeat_predates_this_watchdog = heartbeat.recorded_at_utc <= watchdog_started_at
        since_watchdog_start = (now - watchdog_started_at).total_seconds()
        if heartbeat_predates_this_watchdog and since_watchdog_start <= config.WATCHDOG_STARTUP_GRACE_SECONDS:
            return {}  # same "cannot be judged yet" semantics as the no-heartbeat startup case

        shutdown_grace = config.HEARTBEAT_STALE_AFTER_SECONDS + config.WATCHDOG_SHUTDOWN_GRACE_SECONDS
        if heartbeat.status == WorkerStatus.STOPPING and age <= shutdown_grace:
            judgments[HEARTBEAT_KEY] = None  # ordered shutdown in progress, not a failure
        else:
            judgments[HEARTBEAT_KEY] = (
                "worker", AlertSeverity.CRITICAL,
                (f"Heartbeat obsoleto desde hace {age:.0f}s (último estado conocido: "
                 f"{heartbeat.status}); el proceso puede haberse detenido o estar bloqueado."),
            )
        return judgments  # every other signal is unreliable once the heartbeat itself is stale

    judgments[HEARTBEAT_KEY] = None

    if heartbeat.last_cycle_started_at_utc is not None:
        running_for = (now - heartbeat.last_cycle_started_at_utc).total_seconds()
        finished_after_started = (
            heartbeat.last_cycle_finished_at_utc is not None
            and heartbeat.last_cycle_finished_at_utc >= heartbeat.last_cycle_started_at_utc
        )
        pairs = max(len(config.FOREX_PAIRS), 1)
        # Generous on purpose (section 8: never below the legitimate worst
        # case) — must comfortably exceed one full pass over every pair at
        # the per-call MT5 timeout, plus the heartbeat staleness window.
        stuck_threshold = config.HEARTBEAT_STALE_AFTER_SECONDS + config.MT5_REQUEST_TIMEOUT_SECONDS * pairs * 2
        if not finished_after_started and running_for > stuck_threshold:
            judgments[SCANNER_PROGRESS_KEY] = (
                "scanner", AlertSeverity.CRITICAL,
                (f"El ciclo de escaneo iniciado hace {running_for:.0f}s no ha finalizado "
                 "(posible llamada nativa a MT5 bloqueada; limitación documentada en Fase 3: "
                 "un timeout no puede interrumpir esa llamada, solo degradar la conexión)."),
            )
        else:
            judgments[SCANNER_PROGRESS_KEY] = None

    if heartbeat.mt5_connection_state in ("DEGRADED", "RECONNECTING"):
        judgments[MT5_CONNECTION_KEY] = (
            "mt5", AlertSeverity.WARNING,
            (f"Conexión MT5 en estado {heartbeat.mt5_connection_state} "
             f"({heartbeat.mt5_consecutive_failures} fallo(s) consecutivo(s) de reconexión)."),
        )
    else:
        judgments[MT5_CONNECTION_KEY] = None

    judgments[SQLITE_KEY] = None if heartbeat.sqlite_ok else (
        "sqlite", AlertSeverity.CRITICAL, "El worker reportó un error de SQLite en su último heartbeat.",
    )

    if heartbeat.outbox_failed_count >= _OUTBOX_FAILED_ALERT_THRESHOLD:
        judgments[OUTBOX_KEY] = (
            "outbox", AlertSeverity.WARNING,
            f"{heartbeat.outbox_failed_count} notificaciones en estado FAILED en el outbox.",
        )
    else:
        judgments[OUTBOX_KEY] = None

    return judgments


def apply_judgments(judgments: dict[str, Judgment], alert_manager: AlertManager) -> None:
    for incident_key, verdict in judgments.items():
        if verdict is None:
            alert_manager.resolve_alert(incident_key, f"{incident_key}: condición resuelta")
        else:
            component, severity, message = verdict
            alert_manager.raise_alert(incident_key, component, severity, message)


def run_check_cycle(
    heartbeat_path: str | Path, alert_manager: AlertManager, watchdog_started_at: datetime,
    config: Settings, clock: Any = lambda: datetime.now(UTC),
) -> dict[str, Judgment]:
    heartbeat = read_heartbeat(heartbeat_path)
    judgments = evaluate(heartbeat, clock(), watchdog_started_at, config)
    apply_judgments(judgments, alert_manager)
    return judgments


def write_daily_incident_count(
    repository: AlertRepository, path: str | Path, clock: Any = lambda: datetime.now(UTC),
) -> None:
    """Fase 8 (aislamiento SQLite del watchdog): republishes today's count
    of still-open CRITICAL incidents to a plain file so
    app/monitoring/daily_summary.py (inside the worker, under Wine) never
    needs to open its own connection to this watchdog's private
    ``alert_incidents`` database — that would be the same cross-VFS risk
    this isolation removes, just inverted (writer and reader swapped)."""
    today = clock().date()
    count = repository.count_open_critical_today(today.isoformat())
    write_json_atomic(path, {"date_utc": today.isoformat(), "critical_incidents": count})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Watchdog independiente del Trading Signal Bot")
    parser.add_argument("--once", action="store_true", help="Ejecuta una sola revisión y termina")
    args = parser.parse_args(argv)

    add_rotating_file_handler(logger, "logs/watchdog.log",
                               max_bytes=settings.LOG_MAX_BYTES, backup_count=settings.LOG_BACKUP_COUNT)
    logger.setLevel(logging.INFO)
    # Same idempotency guard as app/core/logger.py's console handler —
    # calling main() more than once in a process (e.g. test_watchdog.py's
    # --once invocations) must never duplicate console output.
    if not any(getattr(h, _CONSOLE_HANDLER_MARKER, False) for h in logger.handlers):
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | watchdog | %(message)s"))
        setattr(stream_handler, _CONSOLE_HANDLER_MARKER, True)
        logger.addHandler(stream_handler)

    started_at = datetime.now(UTC)
    repository = AlertRepository(settings.WATCHDOG_ALERTS_DATABASE_PATH)
    sender = lambda text: send_alert(settings.TELEGRAM_BOT_TOKEN, settings.TELEGRAM_CHAT_ID, text)
    alert_manager = AlertManager(repository, sender, settings)
    logger.info("watchdog | iniciado (verificando %s)", settings.WATCHDOG_HEARTBEAT_FILE)
    _notify_systemd("READY=1")
    try:
        while True:
            # Deliberately broad: this loop is the thing that is supposed to
            # notice everything else failing, so one bad cycle (a transient
            # SQLite error, a Telegram send that raised instead of just
            # returning False, ...) must never take the watchdog process
            # itself down — it would then need a second watchdog to notice.
            try:
                judgments = run_check_cycle(
                    settings.WATCHDOG_HEARTBEAT_FILE, alert_manager, started_at, settings,
                )
            except Exception:
                logger.exception("watchdog | fallo inesperado en el ciclo de verificación")
                judgments = {}
            # Independent try/except: a failure publishing the daily-incident
            # counter must never clobber ``judgments`` (already applied above
            # via apply_judgments regardless of what happens next) nor be
            # reported as a failure of the check cycle itself.
            try:
                write_daily_incident_count(repository, settings.WATCHDOG_DAILY_INCIDENTS_FILE)
            except Exception:
                logger.exception("watchdog | fallo publicando el contador de incidentes diarios")
            problems = {key: verdict for key, verdict in judgments.items() if verdict is not None}
            if problems:
                logger.warning("watchdog | condiciones activas: %s", ", ".join(problems))
            else:
                logger.info("watchdog | sin anomalías")
            # Pinged every iteration that actually completes — success or a
            # handled failure above — never when the loop is genuinely stuck
            # (no I/O here, so this cannot itself hang): that is exactly what
            # lets systemd's WatchdogSec= tell "alive but frozen" apart from
            # "alive and still making progress" without false positives.
            _notify_systemd("WATCHDOG=1")
            if args.once:
                return 0
            time.sleep(settings.WATCHDOG_CHECK_INTERVAL_SECONDS)
    finally:
        repository.close()


if __name__ == "__main__":  # pragma: no cover - exercised via run_check_cycle/evaluate in tests
    raise SystemExit(main())
