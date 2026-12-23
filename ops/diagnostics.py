"""Fase 7, section 13: offline-safe operational diagnostics.

Every check here either reads a local file (SQLite, logs, backups) or shells
out to a local tool (``git``, ``pip``) — none of them need a live MT5 session
or a real Telegram credential, so this command must be runnable on a laptop
with no broker account at all, which is deliberate (section 13: "no requerir
una cuenta real para ejecutar las comprobaciones que puedan hacerse
offline"). It uses ``app.repositories.migrations`` (Fase 4, unchanged) for
the schema version.

Fase 8 (aislamiento SQLite del watchdog) changed what
``app.monitoring.watchdog.read_heartbeat`` means: it now reads the
watchdog's own small JSON file, never ``signals.db``, so it is no longer
the right tool for what this module has always actually wanted — the
*worker's* ``heartbeats`` SQLite row, read offline from any machine, for a
`heartbeats` table that app/monitoring/heartbeat_service.py still writes
unchanged. ``_read_worker_heartbeat_row`` below reproduces exactly the
read-only, single-SELECT, open/close-every-call logic ``read_heartbeat``
used before Fase 8 (this file's own regression suite — test/test_ops_
diagnostics.py — pinned that exact behaviour and is what caught the
mismatch) rather than importing a function whose contract changed out
from under it.

Nothing printed by this module ever includes ``TELEGRAM_BOT_TOKEN``,
``TELEGRAM_CHAT_ID`` or any other credential — it never reads those fields
off ``Settings`` in the first place, let alone prints them (section 13:
"no imprimir contraseñas, tokens ni datos sensibles").

A status of ``OK`` is only ever returned for something this process actually
checked; anything it could not check — a database that doesn't exist yet, a
dependency scan skipped because ``--deep`` wasn't passed — is reported as
``NOT_VERIFIED`` (section 13: "no declarar HEALTHY a un servicio cuya salud
no pudo comprobarse"), never silently treated as fine.
"""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from app.monitoring.models import WorkerStatus
from app.monitoring.watchdog import HeartbeatRow
from app.repositories.migrations import SCHEMA_VERSION, current_version


def _read_worker_heartbeat_row(path: str | Path) -> HeartbeatRow | None:
    """Read-only: opens its own connection, issues a single SELECT, closes.
    Returns None if the database/table/row does not exist yet. Deliberately
    only guards against that (``sqlite3.OperationalError``) — a genuinely
    *corrupt* file still opens but fails with ``sqlite3.DatabaseError`` on
    the SELECT, which is left to propagate to ``_heartbeat_items``'s own
    try/except, exactly as this module already expected before Fase 8."""
    try:
        # as_uri() yields a correct file:// URI on both Windows ("D:\..." ->
        # "file:///D:/...") and POSIX; building one by hand from a bare
        # Windows path would mangle the drive letter and backslashes.
        uri = f"{Path(path).resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.OperationalError:
        return None  # file does not exist yet
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM heartbeats WHERE id = 1").fetchone()
    except sqlite3.OperationalError:
        return None  # table not migrated yet
    finally:
        conn.close()
    if row is None:
        return None

    def parse(value: str | None) -> datetime | None:
        return datetime.fromisoformat(value) if value is not None else None

    return HeartbeatRow(
        recorded_at_utc=parse(row["recorded_at_utc"]), status=row["status"],
        last_cycle_started_at_utc=parse(row["last_cycle_started_at_utc"]),
        last_cycle_finished_at_utc=parse(row["last_cycle_finished_at_utc"]),
        mt5_connection_state=row["mt5_connection_state"],
        mt5_consecutive_failures=row["mt5_consecutive_failures"],
        sqlite_ok=bool(row["sqlite_ok"]), outbox_failed_count=row["outbox_failed_count"],
    )


class DiagnosticStatus(StrEnum):
    OK = "OK"
    WARNING = "WARNING"
    ERROR = "ERROR"
    NOT_VERIFIED = "NOT_VERIFIED"


@dataclass(slots=True)
class DiagnosticItem:
    name: str
    status: DiagnosticStatus
    detail: str


def _git_commit(repo_root: Path) -> DiagnosticItem:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=repo_root,
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return DiagnosticItem("git_commit", DiagnosticStatus.NOT_VERIFIED, f"git no disponible: {exc}")
    if result.returncode != 0:
        return DiagnosticItem("git_commit", DiagnosticStatus.NOT_VERIFIED, result.stderr.strip() or "git rev-parse falló")
    return DiagnosticItem("git_commit", DiagnosticStatus.OK, result.stdout.strip())


def _python_version() -> DiagnosticItem:
    info = sys.version_info
    detail = f"{info.major}.{info.minor}.{info.micro} ({sys.executable})"
    # CI pins 3.12 x64 specifically for MetaTrader5 wheel availability
    # (see .github/workflows/ci.yml) — not a hard runtime requirement, so a
    # mismatch is a WARNING to double-check wheel availability, not an ERROR.
    if (info.major, info.minor) != (3, 12):
        return DiagnosticItem("python_version", DiagnosticStatus.WARNING,
                               f"{detail} — CI y el paquete MetaTrader5 están verificados contra 3.12 x64")
    return DiagnosticItem("python_version", DiagnosticStatus.OK, detail)


def _pip_check(deep: bool) -> DiagnosticItem:
    if not deep:
        return DiagnosticItem("dependencies", DiagnosticStatus.NOT_VERIFIED,
                               "omitido (requiere --deep: ejecuta 'python -m pip check')")
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pip", "check"], capture_output=True, text=True,
            timeout=60, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return DiagnosticItem("dependencies", DiagnosticStatus.NOT_VERIFIED, f"no se pudo ejecutar pip check: {exc}")
    if result.returncode != 0:
        return DiagnosticItem("dependencies", DiagnosticStatus.ERROR, result.stdout.strip() or result.stderr.strip())
    return DiagnosticItem("dependencies", DiagnosticStatus.OK, "pip check: sin requisitos rotos")


def _heartbeat_items(database_path: Path, stale_after_seconds: float, outbox_failed_threshold: int) -> list[DiagnosticItem]:
    try:
        heartbeat: HeartbeatRow | None = _read_worker_heartbeat_row(database_path)
    except sqlite3.DatabaseError:
        # _read_worker_heartbeat_row only guards against a missing
        # file/table; a *corrupt* file still opens but fails on the SELECT
        # with "file is not a database". Handled defensively here, on the
        # Fase 7 side, rather than inside that helper.
        not_verified = DiagnosticStatus.NOT_VERIFIED
        return [
            DiagnosticItem("worker_heartbeat", not_verified, "no se pudo leer: la base parece corrupta"),
            DiagnosticItem("mt5_connection", not_verified, "sin dato: la base parece corrupta"),
            DiagnosticItem("outbox", not_verified, "sin dato: la base parece corrupta"),
        ]
    if heartbeat is None:
        not_verified = DiagnosticStatus.NOT_VERIFIED
        return [
            DiagnosticItem("worker_heartbeat", not_verified, "sin heartbeat registrado (worker nunca iniciado aquí, o base nueva)"),
            DiagnosticItem("mt5_connection", not_verified, "sin dato: depende del heartbeat del worker"),
            DiagnosticItem("outbox", not_verified, "sin dato: depende del heartbeat del worker"),
        ]

    age = (datetime.now(UTC) - heartbeat.recorded_at_utc).total_seconds()
    if age > stale_after_seconds and heartbeat.status != WorkerStatus.STOPPING:
        worker_status, worker_detail = DiagnosticStatus.ERROR, f"heartbeat obsoleto desde hace {age:.0f}s (estado registrado: {heartbeat.status})"
    elif heartbeat.status == WorkerStatus.DEGRADED:
        worker_status, worker_detail = DiagnosticStatus.WARNING, f"worker en DEGRADED (hace {age:.0f}s)"
    else:
        worker_status, worker_detail = DiagnosticStatus.OK, f"heartbeat hace {age:.0f}s, estado {heartbeat.status}"

    if heartbeat.mt5_connection_state in ("DEGRADED", "RECONNECTING"):
        mt5_status = DiagnosticStatus.WARNING
    elif heartbeat.mt5_connection_state is None:
        mt5_status = DiagnosticStatus.NOT_VERIFIED
    else:
        mt5_status = DiagnosticStatus.OK
    mt5_detail = f"estado={heartbeat.mt5_connection_state}, fallos consecutivos={heartbeat.mt5_consecutive_failures}"

    outbox_status = DiagnosticStatus.WARNING if heartbeat.outbox_failed_count >= outbox_failed_threshold else DiagnosticStatus.OK
    outbox_detail = f"fallidas={heartbeat.outbox_failed_count}"

    return [
        DiagnosticItem("worker_heartbeat", worker_status, worker_detail),
        DiagnosticItem("mt5_connection", mt5_status, mt5_detail),
        DiagnosticItem("outbox", outbox_status, outbox_detail),
    ]


def _sqlite_items(database_path: Path) -> list[DiagnosticItem]:
    if not database_path.is_file():
        return [DiagnosticItem("sqlite_integrity", DiagnosticStatus.NOT_VERIFIED, f"no existe: {database_path}"),
                DiagnosticItem("schema_version", DiagnosticStatus.NOT_VERIFIED, "sin base de datos que leer")]
    size_mb = database_path.stat().st_size / 1_048_576
    try:
        uri = f"{database_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.OperationalError as exc:
        return [DiagnosticItem("sqlite_integrity", DiagnosticStatus.ERROR, f"no se pudo abrir: {exc}"),
                DiagnosticItem("schema_version", DiagnosticStatus.NOT_VERIFIED, "no se pudo abrir la base")]
    try:
        quick = conn.execute("PRAGMA quick_check").fetchone()[0]
        version = current_version(conn)
    except sqlite3.DatabaseError as exc:
        return [DiagnosticItem("sqlite_integrity", DiagnosticStatus.ERROR, f"archivo no es una base SQLite válida: {exc}"),
                DiagnosticItem("schema_version", DiagnosticStatus.NOT_VERIFIED, "no se pudo leer: archivo inválido")]
    finally:
        conn.close()

    integrity_item = (
        DiagnosticItem("sqlite_integrity", DiagnosticStatus.OK, f"quick_check=ok ({size_mb:.2f} MB)")
        if quick == "ok" else
        DiagnosticItem("sqlite_integrity", DiagnosticStatus.ERROR, f"quick_check={quick}")
    )
    if version > SCHEMA_VERSION:
        schema_item = DiagnosticItem("schema_version", DiagnosticStatus.ERROR,
                                      f"base en versión {version}, código soporta {SCHEMA_VERSION} (código desactualizado)")
    elif version < SCHEMA_VERSION:
        schema_item = DiagnosticItem("schema_version", DiagnosticStatus.WARNING,
                                      f"base en versión {version}, código en {SCHEMA_VERSION} (se migrará al iniciar)")
    else:
        schema_item = DiagnosticItem("schema_version", DiagnosticStatus.OK, f"versión {version}")
    return [integrity_item, schema_item]


def _logs_item(logs_dir: Path) -> DiagnosticItem:
    try:
        logs_dir.mkdir(parents=True, exist_ok=True)
        probe = logs_dir / ".diagnostics_write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        return DiagnosticItem("logs_directory", DiagnosticStatus.ERROR, f"no escribible: {exc}")
    files = list(logs_dir.glob("*.log"))
    total_mb = sum(f.stat().st_size for f in files) / 1_048_576
    return DiagnosticItem("logs_directory", DiagnosticStatus.OK, f"{len(files)} archivo(s), {total_mb:.2f} MB")


def _disk_space_item(path: Path, *, warn_below_mb: float) -> DiagnosticItem:
    target = path if path.exists() else path.parent
    try:
        free_mb = shutil.disk_usage(target).free / 1_048_576
    except OSError as exc:
        return DiagnosticItem("disk_space", DiagnosticStatus.NOT_VERIFIED, str(exc))
    status = DiagnosticStatus.WARNING if free_mb < warn_below_mb else DiagnosticStatus.OK
    return DiagnosticItem("disk_space", status, f"{free_mb:.0f} MB libres en {target}")


def _last_backup_item(backup_dir: Path, prefix: str, *, warn_older_than_hours: float) -> DiagnosticItem:
    if not backup_dir.is_dir():
        return DiagnosticItem("last_backup", DiagnosticStatus.NOT_VERIFIED, f"directorio inexistente: {backup_dir}")
    backups = sorted(backup_dir.glob(f"{prefix}-*.db"))
    if not backups:
        return DiagnosticItem("last_backup", DiagnosticStatus.NOT_VERIFIED, "sin backups todavía")
    latest = backups[-1]
    age_hours = (datetime.now(UTC).timestamp() - latest.stat().st_mtime) / 3600
    status = DiagnosticStatus.WARNING if age_hours > warn_older_than_hours else DiagnosticStatus.OK
    return DiagnosticItem("last_backup", status, f"{latest.name}, hace {age_hours:.1f}h")


def run_diagnostics(
    *, repo_root: Path, database_path: Path, backup_dir: Path, backup_prefix: str, logs_dir: Path,
    heartbeat_stale_after_seconds: float = 180.0, outbox_failed_threshold: int = 3,
    disk_warn_below_mb: float = 500.0, backup_warn_older_than_hours: float = 36.0, deep: bool = False,
) -> list[DiagnosticItem]:
    items = [_git_commit(repo_root), _python_version(), _pip_check(deep)]
    items.extend(_heartbeat_items(database_path, heartbeat_stale_after_seconds, outbox_failed_threshold))
    items.extend(_sqlite_items(database_path))
    items.append(_logs_item(logs_dir))
    items.append(_disk_space_item(database_path, warn_below_mb=disk_warn_below_mb))
    items.append(_last_backup_item(backup_dir, backup_prefix, warn_older_than_hours=backup_warn_older_than_hours))
    return items


def _print_report(items: list[DiagnosticItem]) -> int:
    width = max(len(item.name) for item in items)
    worst = DiagnosticStatus.OK
    order = {DiagnosticStatus.OK: 0, DiagnosticStatus.NOT_VERIFIED: 1, DiagnosticStatus.WARNING: 2, DiagnosticStatus.ERROR: 3}
    for item in items:
        print(f"{item.status.value:<13} {item.name.ljust(width)} | {item.detail}")
        if order[item.status] > order[worst]:
            worst = item.status
    print(f"\nResultado global: {worst.value}")
    return {DiagnosticStatus.OK: 0, DiagnosticStatus.NOT_VERIFIED: 0,
            DiagnosticStatus.WARNING: 1, DiagnosticStatus.ERROR: 2}[worst]


def main(argv: list[str] | None = None) -> int:
    import argparse

    from app.core.config import settings

    parser = argparse.ArgumentParser(description="Diagnóstico operativo del Trading Signal Bot (Fase 7)")
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--database-path", default=settings.DATABASE_PATH)
    parser.add_argument("--backup-dir", default="backups")
    parser.add_argument("--backup-prefix", default=Path(settings.DATABASE_PATH).stem)
    parser.add_argument("--logs-dir", default="logs")
    parser.add_argument("--deep", action="store_true", help="Ejecuta además 'pip check' (más lento)")
    args = parser.parse_args(argv)

    items = run_diagnostics(
        repo_root=Path(args.repo_root), database_path=Path(args.database_path),
        backup_dir=Path(args.backup_dir), backup_prefix=args.backup_prefix,
        logs_dir=Path(args.logs_dir), deep=args.deep,
    )
    return _print_report(items)


if __name__ == "__main__":  # pragma: no cover - exercised via run_diagnostics in tests
    raise SystemExit(main())
