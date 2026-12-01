"""Fase 7, sections 6-7: OS-process lifecycle supervisor.

Responsibility split (section 7, explicit in the brief):

    WATCHDOG (Fase 5, app/monitoring/watchdog.py, UNCHANGED): detects
    failures and lack of progress by reading the heartbeat row the worker
    already writes to SQLite. It never starts, stops or restarts anything.

    SUPERVISOR (this module, new): starts a named child process, prevents a
    second instance of the same name (ops.process_lock), waits for it to
    exit, and decides whether to restart it — with a bounded number of
    retries and exponential backoff, never an infinite crash loop. It never
    inspects *why* the worker is unhealthy at the heartbeat level — that is
    the watchdog's job — it only reacts to the OS-level fact that the
    process it launched has exited, or that an operator asked it to stop.

This keeps watchdog and supervisor from ever fighting over the same
process: the watchdog only ever raises/resolves Telegram alerts; only the
supervisor ever calls ``Popen``/sends a stop signal/restarts anything. A
transient MT5 disconnect that Fase 3's own reconnection logic absorbs never
reaches this module at all — the worker process stays running, so the
supervisor has nothing to decide (section 7: "no considerar una caída
temporal de MT5 ... motivo automático para reiniciar todo el sistema").

Only the exact ``subprocess.Popen`` handle this module itself created is
ever signalled or waited on — never a system-wide process search, never
``taskkill`` by image name (section 6: "no matar procesos ajenos al
proyecto").
"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import subprocess
import sys
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from app.monitoring.models import WorkerStatus
from ops.process_lock import LockHeldError, ProcessLock

logger = logging.getLogger("forex_signal_supervisor")


class StopReason(StrEnum):
    OPERATOR_REQUESTED = "OPERATOR_REQUESTED"
    MAX_RESTARTS_EXCEEDED = "MAX_RESTARTS_EXCEEDED"
    START_FAILED = "START_FAILED"


@dataclass(slots=True)
class RestartPolicy:
    """Bounded-retry, exponential-backoff restart policy (section 6:
    "límite de reintentos" + "backoff"; section 6: "evitar ciclos de
    reinicio infinitos")."""

    max_restarts: int = 5
    window_seconds: float = 600.0
    initial_backoff_seconds: float = 5.0
    max_backoff_seconds: float = 300.0
    backoff_multiplier: float = 2.0

    def __post_init__(self) -> None:
        if self.max_restarts < 0:
            raise ValueError("max_restarts no puede ser negativo")
        if self.initial_backoff_seconds <= 0 or self.max_backoff_seconds <= 0:
            raise ValueError("los valores de backoff deben ser positivos")
        if self.backoff_multiplier <= 1:
            raise ValueError("backoff_multiplier debe ser mayor que 1")


@dataclass(slots=True)
class RestartTracker:
    """Pure bookkeeping (no I/O, no sleep — mirrors the style of
    app/monitoring/watchdog.py's ``evaluate()`` so it can be driven
    deterministically from tests with a fake clock)."""

    policy: RestartPolicy
    _restarts: deque[float] = field(default_factory=deque)

    def _prune(self, now: float) -> None:
        cutoff = now - self.policy.window_seconds
        while self._restarts and self._restarts[0] < cutoff:
            self._restarts.popleft()

    def restarts_in_window(self, now: float) -> int:
        self._prune(now)
        return len(self._restarts)

    def should_give_up(self, now: float) -> bool:
        return self.restarts_in_window(now) >= self.policy.max_restarts

    def next_backoff_seconds(self, now: float) -> float:
        count = self.restarts_in_window(now)
        backoff = self.policy.initial_backoff_seconds * (self.policy.backoff_multiplier ** count)
        return min(backoff, self.policy.max_backoff_seconds)

    def record_restart(self, now: float) -> None:
        self._prune(now)
        self._restarts.append(now)


@dataclass(slots=True)
class SupervisorState:
    name: str
    status: WorkerStatus
    pid: int | None
    updated_at_utc: str
    restarts_in_window: int
    last_exit_code: int | None = None
    last_stop_reason: str | None = None
    detail: str = ""

    def to_json(self) -> str:
        return json.dumps(
            {
                "name": self.name, "status": str(self.status), "pid": self.pid,
                "updated_at_utc": self.updated_at_utc, "restarts_in_window": self.restarts_in_window,
                "last_exit_code": self.last_exit_code, "last_stop_reason": self.last_stop_reason,
                "detail": self.detail,
            },
            indent=2,
        )

    @classmethod
    def from_json(cls, text: str) -> SupervisorState:
        data = json.loads(text)
        return cls(
            name=data["name"], status=WorkerStatus(data["status"]), pid=data["pid"],
            updated_at_utc=data["updated_at_utc"], restarts_in_window=data["restarts_in_window"],
            last_exit_code=data.get("last_exit_code"), last_stop_reason=data.get("last_stop_reason"),
            detail=data.get("detail", ""),
        )


class SupervisorStateStore:
    """Writes ``<name>.state.json`` so ``status.ps1``/``ops.diagnostics`` can
    report the supervisor's view without sharing memory with its process."""

    def __init__(self, name: str, directory: Path) -> None:
        self.name = name
        self.directory = directory

    @property
    def path(self) -> Path:
        return self.directory / f"{self.name}.state.json"

    def write(self, state: SupervisorState) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(state.to_json(), encoding="utf-8")
        tmp.replace(self.path)

    def read(self) -> SupervisorState | None:
        try:
            return SupervisorState.from_json(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, KeyError, ValueError):
            return None


class Supervisor:
    """Owns the lifecycle of exactly one named child process."""

    def __init__(
        self, name: str, command: list[str], state_dir: Path, *,
        policy: RestartPolicy | None = None, clock: Callable[[], float] = time.monotonic,
        stop_grace_seconds: float = 30.0,
    ) -> None:
        self.name = name
        self.command = command
        self.state_dir = state_dir
        self.policy = policy or RestartPolicy()
        self.tracker = RestartTracker(self.policy)
        self.clock = clock
        self.stop_grace_seconds = stop_grace_seconds
        self.lock = ProcessLock(name, state_dir)
        self.store = SupervisorStateStore(name, state_dir)
        self._stop_requested = False
        self._process: subprocess.Popen | None = None

    @property
    def stop_sentinel(self) -> Path:
        return self.state_dir / f"{self.name}.stop"

    def _write_state(self, status: WorkerStatus, *, pid: int | None, exit_code: int | None = None,
                      stop_reason: str | None = None, detail: str = "") -> None:
        self.store.write(SupervisorState(
            name=self.name, status=status, pid=pid, updated_at_utc=datetime.now(UTC).isoformat(),
            restarts_in_window=self.tracker.restarts_in_window(self.clock()),
            last_exit_code=exit_code, last_stop_reason=stop_reason, detail=detail,
        ))

    def _spawn(self) -> subprocess.Popen:
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
        return subprocess.Popen(self.command, creationflags=creationflags)

    def request_stop(self) -> None:
        """Operator-initiated shutdown (section 7: 'apagado solicitado por
        el operador' must never be mistaken for a crash that triggers a
        restart). Writes a sentinel file so a *separate* ``stop-worker.ps1``
        invocation (a different OS process than the one running the
        supervisor loop) can request this too."""
        self._stop_requested = True
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.stop_sentinel.touch()

    def _stop_was_requested(self) -> bool:
        return self._stop_requested or self.stop_sentinel.exists()

    def _signal_stop(self, process: subprocess.Popen) -> None:
        """Ask the child to shut down the way app/main.py already expects:
        it installs a SIGBREAK handler for exactly this (see main.py's
        ``_run()`` docstring on Windows signal delivery), so this reuses
        that existing ordered-shutdown path instead of building a new one."""
        if sys.platform == "win32":
            process.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            process.send_signal(signal.SIGTERM)

    def run_once(self) -> int:
        """Start the child, wait for it to exit, return its exit code.

        Raises ``LockHeldError`` if another live instance already holds the
        lock — the caller (``run_forever``/the CLI) must not retry blindly
        on that, since retrying would just race the other holder.
        """
        with self.lock:
            self._write_state(WorkerStatus.STARTING, pid=None)
            try:
                self._process = self._spawn()
            except OSError as exc:
                self._write_state(WorkerStatus.UNHEALTHY, pid=None, detail=f"No se pudo iniciar: {exc}")
                raise
            self._write_state(WorkerStatus.HEALTHY, pid=self._process.pid)
            logger.info("supervisor | %s iniciado (PID %s)", self.name, self._process.pid)
            try:
                while self._process.poll() is None:
                    if self._stop_was_requested():
                        self._write_state(WorkerStatus.STOPPING, pid=self._process.pid)
                        self._signal_stop(self._process)
                        try:
                            self._process.wait(timeout=self.stop_grace_seconds)
                        except subprocess.TimeoutExpired:
                            logger.warning(
                                "supervisor | %s no respondió al apagado ordenado en %ss; "
                                "terminando el PID exacto que este supervisor inició",
                                self.name, self.stop_grace_seconds,
                            )
                            self._process.kill()
                            self._process.wait()
                        break
                    time.sleep(0.5)
            finally:
                exit_code = self._process.returncode
            stop_reason = StopReason.OPERATOR_REQUESTED if self._stop_was_requested() else None
            # A clean exit (code 0) is reported STOPPED regardless of why —
            # run_forever() is the one place that decides whether a clean
            # exit should be restarted; this status only describes what the
            # OS process itself did.
            final_status = WorkerStatus.STOPPED if stop_reason or exit_code == 0 else WorkerStatus.UNHEALTHY
            self._write_state(final_status, pid=None, exit_code=exit_code, stop_reason=stop_reason)
            return exit_code

    def run_forever(self) -> int:
        """Restart loop with backoff; returns 0 on an operator-requested
        stop, non-zero if it gave up after exhausting ``max_restarts``."""
        while True:
            try:
                exit_code = self.run_once()
            except LockHeldError as exc:
                logger.error("supervisor | %s", exc)
                return 1

            if self._stop_was_requested():
                logger.info("supervisor | %s detenido por el operador (exit=%s)", self.name, exit_code)
                self.stop_sentinel.unlink(missing_ok=True)
                return 0

            now = self.clock()
            if exit_code == 0:
                # A clean, non-requested exit is still worth restarting
                # (the worker is expected to run until stopped) but is not
                # counted as a *failure* restart against the backoff budget.
                logger.info("supervisor | %s terminó limpio sin solicitud de apagado; reiniciando", self.name)
                continue

            if self.tracker.should_give_up(now):
                self._write_state(
                    WorkerStatus.UNHEALTHY, pid=None, exit_code=exit_code,
                    stop_reason=StopReason.MAX_RESTARTS_EXCEEDED,
                    detail=(f"{self.tracker.restarts_in_window(now)} reinicios en "
                            f"{self.policy.window_seconds:.0f}s; se detiene el supervisor, "
                            "requiere intervención del operador"),
                )
                logger.error("supervisor | %s: límite de reintentos alcanzado, no se reiniciará más", self.name)
                return 1

            backoff = self.tracker.next_backoff_seconds(now)
            self.tracker.record_restart(now)
            self._write_state(
                WorkerStatus.DEGRADED, pid=None, exit_code=exit_code,
                detail=f"Reiniciando en {backoff:.1f}s tras salida con código {exit_code}",
            )
            logger.warning(
                "supervisor | %s salió con código %s; reintentando en %.1fs (%d/%d en la ventana)",
                self.name, exit_code, backoff, self.tracker.restarts_in_window(now) + 1, self.policy.max_restarts,
            )
            time.sleep(backoff)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Supervisor de procesos del Trading Signal Bot (Fase 7)")
    parser.add_argument("--name", required=True, choices=("worker", "watchdog"))
    parser.add_argument("--state-dir", default="ops_state")
    parser.add_argument("--max-restarts", type=int, default=5)
    parser.add_argument("--window-seconds", type=float, default=600.0)
    parser.add_argument(
        "--command-json", dest="command_json", default=None,
        help=('Reemplaza el comando por defecto de --name con un array JSON, p.ej. '
              '--command-json [\\"python\\",\\"-c\\",\\"pass\\"] (uso avanzado: un Python no '
              "estándar, flags extra, o un doble inerte para pruebas de deploy/windows/ — "
              "nunca se usa automáticamente en producción, solo cuando se pasa explícitamente). "
              "Un solo argumento JSON, en vez de --command con nargs, porque un valor como "
              "'-c' empezando con '-' rompería el parseo normal de argparse."),
    )
    return parser


_COMMANDS: dict[str, list[str]] = {
    "worker": [sys.executable, "main.py"],
    "watchdog": [sys.executable, "-m", "app.monitoring.watchdog"],
}


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    policy = RestartPolicy(max_restarts=args.max_restarts, window_seconds=args.window_seconds)
    command = json.loads(args.command_json) if args.command_json else _COMMANDS[args.name]
    supervisor = Supervisor(
        args.name, command, Path(args.state_dir), policy=policy,
    )
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    return supervisor.run_forever()


if __name__ == "__main__":  # pragma: no cover - exercised via Supervisor directly in tests
    raise SystemExit(main())
