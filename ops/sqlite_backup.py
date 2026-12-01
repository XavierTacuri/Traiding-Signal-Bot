"""Fase 7, sections 8-9: consistent SQLite backup/restore for the Fase 4
database (signals, pending_setups, notification_outbox, signal_events,
heartbeats, alert_incidents — whichever tables actually exist; this module
never assumes a fixed list and never fails just because one is absent).

Backup uses SQLite's Online Backup API (``sqlite3.Connection.backup()``),
never a raw file copy. A plain copy of ``signals.db`` while the worker holds
it open in WAL mode can capture the main file mid-write with the matching
``-wal``/``-shm`` files missing or stale, producing a backup that looks
fine until something tries to read it. ``Connection.backup()`` goes through
SQLite's own page-level API against a live connection and is the
documented-safe way to copy a WAL-mode database while it is in use — see
``research/README.md``-style precision: this is *not* a custom WAL
reimplementation, it is the stdlib wrapper around ``sqlite3_backup_init``.

Every backup is written to a temporary file first, integrity-checked, and
only renamed into its final name (atomic ``Path.replace``) if that check
passes — "no sobrescribir el backup anterior hasta validar el nuevo" is
satisfied for free because the final name is never reused: each backup gets
its own UTC timestamp, and retention pruning only ever removes an *older*,
already-validated backup after the new one is confirmed good.

Restore never writes onto a live path: ``restore_backup`` always produces a
new file next to (never instead of) whatever is already there, matching
section 9's "no restaurar encima de una base activa / no borrar datos
originales automáticamente". Swapping the restored file into production is
a separate, explicit operator action (``restore-sqlite.ps1`` documents the
exact steps), deliberately not automated here.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

_TIMESTAMP_FORMAT = "%Y%m%dT%H%M%SZ"
_KNOWN_TABLES = (
    "signals", "pending_setups", "notification_outbox", "signal_events",
    "heartbeats", "daily_stats", "daily_summaries_sent", "alert_incidents",
)
_MINIMUM_FREE_BYTES_MARGIN = 50 * 1024 * 1024  # 50 MB headroom beyond the copy itself


class BackupError(RuntimeError):
    """A backup could not be produced or did not pass integrity checks."""


class RestoreError(RuntimeError):
    """A restore could not be produced or did not pass integrity checks."""


class InsufficientDiskSpaceError(BackupError):
    pass


@dataclass(slots=True)
class BackupResult:
    path: Path
    manifest_path: Path
    sha256: str
    size_bytes: int
    schema_version: int
    table_counts: dict[str, int]
    created_at_utc: datetime
    pruned: list[Path] = field(default_factory=list)


@dataclass(slots=True)
class VerifyResult:
    path: Path
    ok: bool
    integrity_check: str
    quick_check: str
    sha256: str | None = None
    sha256_matches_manifest: bool | None = None
    detail: str = ""


def _table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    existing = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    counts: dict[str, int] = {}
    for table in _KNOWN_TABLES:
        if table in existing:
            counts[table] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    return counts


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _readonly_uri(path: Path) -> str:
    # Matches app/monitoring/watchdog.py's read_heartbeat(): as_uri() already
    # produces a correct file:// URI on both Windows and POSIX, so the query
    # string is simply appended rather than reassembled by hand.
    return f"{path.resolve().as_uri()}?mode=ro"


def _run_checks(path: Path) -> tuple[str, str]:
    conn = sqlite3.connect(_readonly_uri(path), uri=True)
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        quick = conn.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        conn.close()
    return integrity, quick


def ensure_sufficient_disk_space(source_path: Path, backup_dir: Path) -> None:
    needed = source_path.stat().st_size + _MINIMUM_FREE_BYTES_MARGIN
    free = shutil.disk_usage(backup_dir if backup_dir.exists() else backup_dir.parent).free
    if free < needed:
        raise InsufficientDiskSpaceError(
            f"Espacio insuficiente para respaldar {source_path.name}: se requieren "
            f"~{needed / 1_048_576:.1f} MB, hay {free / 1_048_576:.1f} MB libres en {backup_dir}."
        )


def _existing_backups(backup_dir: Path, prefix: str) -> list[Path]:
    return sorted(backup_dir.glob(f"{prefix}-*.db"))


def backup_database(
    source_path: str | Path, backup_dir: str | Path, *, label: str | None = None,
    keep: int = 14, clock: object = None,
) -> BackupResult:
    """Create one verified backup of ``source_path`` under ``backup_dir``.

    ``keep`` is the retention count (section 8: "retención configurable");
    pruning only removes backups *older* than the one just created, and only
    after the new one has passed its integrity checks.
    """
    source = Path(source_path)
    if not source.is_file():
        raise BackupError(f"No existe la base de datos a respaldar: {source}")
    directory = Path(backup_dir)
    directory.mkdir(parents=True, exist_ok=True)
    ensure_sufficient_disk_space(source, directory)

    now = datetime.now(UTC) if clock is None else clock()  # type: ignore[operator]
    prefix = label or source.stem
    stamp = now.strftime(_TIMESTAMP_FORMAT)
    final_path = directory / f"{prefix}-{stamp}.db"
    tmp_path = directory / f"{prefix}-{stamp}.db.tmp"
    if tmp_path.exists():
        tmp_path.unlink()

    source_conn = sqlite3.connect(str(source))
    try:
        dest_conn = sqlite3.connect(str(tmp_path))
        try:
            source_conn.backup(dest_conn)  # Online Backup API — safe against a live WAL writer
            schema_version = dest_conn.execute("PRAGMA user_version").fetchone()[0]
            table_counts = _table_counts(dest_conn)
        finally:
            dest_conn.close()
    except sqlite3.Error as exc:
        tmp_path.unlink(missing_ok=True)
        raise BackupError(f"Falló la copia vía Online Backup API: {exc}") from exc
    finally:
        source_conn.close()

    integrity, quick = _run_checks(tmp_path)
    if integrity != "ok" or quick != "ok":
        tmp_path.unlink(missing_ok=True)
        raise BackupError(
            f"El backup recién creado no pasó la verificación de integridad "
            f"(integrity_check={integrity!r}, quick_check={quick!r}); descartado, "
            "no se sobrescribió ningún backup anterior."
        )

    checksum = _sha256_of(tmp_path)
    size_bytes = tmp_path.stat().st_size
    tmp_path.replace(final_path)  # atomic — only now does the final name exist

    manifest_path = final_path.with_suffix(".manifest.json")
    manifest = {
        "source_path": str(source), "backup_path": str(final_path),
        "created_at_utc": now.isoformat(), "sha256": checksum, "size_bytes": size_bytes,
        "schema_version": schema_version, "table_counts": table_counts,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")

    pruned = _prune_old_backups(directory, prefix, keep=keep)

    return BackupResult(
        path=final_path, manifest_path=manifest_path, sha256=checksum, size_bytes=size_bytes,
        schema_version=schema_version, table_counts=table_counts, created_at_utc=now, pruned=pruned,
    )


def _prune_old_backups(backup_dir: Path, prefix: str, *, keep: int) -> list[Path]:
    backups = _existing_backups(backup_dir, prefix)
    if len(backups) <= keep:
        return []
    removed: list[Path] = []
    for old in backups[: len(backups) - keep]:
        old.unlink(missing_ok=True)
        old.with_suffix(".manifest.json").unlink(missing_ok=True)
        removed.append(old)
    return removed


def verify_backup(path: str | Path) -> VerifyResult:
    backup_path = Path(path)
    if not backup_path.is_file():
        return VerifyResult(backup_path, ok=False, integrity_check="N/D", quick_check="N/D",
                             detail="El archivo de backup no existe")
    try:
        integrity, quick = _run_checks(backup_path)
    except sqlite3.Error as exc:
        return VerifyResult(backup_path, ok=False, integrity_check="N/D", quick_check="N/D",
                             detail=f"No se pudo abrir el backup: {exc}")

    manifest_path = backup_path.with_suffix(".manifest.json")
    checksum = _sha256_of(backup_path)
    matches: bool | None = None
    detail = ""
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            matches = manifest.get("sha256") == checksum
            if not matches:
                detail = "El checksum no coincide con el manifiesto; el archivo pudo ser modificado"
        except (json.JSONDecodeError, OSError):
            detail = "No se pudo leer el manifiesto; el backup se verifica solo con integrity_check"
    else:
        detail = "Sin manifiesto asociado; solo se verificó integrity_check/quick_check"

    ok = integrity == "ok" and quick == "ok" and matches is not False
    return VerifyResult(backup_path, ok=ok, integrity_check=integrity, quick_check=quick,
                         sha256=checksum, sha256_matches_manifest=matches, detail=detail)


def list_backups(backup_dir: str | Path, prefix: str) -> Sequence[Path]:
    return _existing_backups(Path(backup_dir), prefix)


def restore_backup(
    backup_path: str | Path, destination_dir: str | Path, *, verify: bool = True,
    clock: object = None,
) -> Path:
    """Restore ``backup_path`` into a *new* file under ``destination_dir``.

    Never touches an existing "live" database: the returned path always has
    a fresh name (``<stem>.restored-<timestamp>.db``), so the caller must
    explicitly decide to stop the worker and swap files in afterwards —
    that decision is out of scope for this function on purpose (section 9).
    """
    source = Path(backup_path)
    if not source.is_file():
        raise RestoreError(f"No existe el backup a restaurar: {source}")
    if verify:
        result = verify_backup(source)
        if not result.ok:
            raise RestoreError(
                f"El backup no pasó la verificación (integrity_check={result.integrity_check!r}, "
                f"quick_check={result.quick_check!r}, {result.detail}); restauración abortada."
            )

    destination = Path(destination_dir)
    destination.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC) if clock is None else clock()  # type: ignore[operator]
    stamp = now.strftime(_TIMESTAMP_FORMAT)
    target = destination / f"{source.stem}.restored-{stamp}.db"
    if target.exists():
        raise RestoreError(f"El destino ya existe, no se sobrescribe: {target}")

    source_conn = sqlite3.connect(_readonly_uri(source), uri=True)
    try:
        dest_conn = sqlite3.connect(str(target))
        try:
            source_conn.backup(dest_conn)
        finally:
            dest_conn.close()
    except sqlite3.Error as exc:
        target.unlink(missing_ok=True)
        raise RestoreError(f"Falló la restauración vía Online Backup API: {exc}") from exc
    finally:
        source_conn.close()

    integrity, quick = _run_checks(target)
    if integrity != "ok" or quick != "ok":
        target.unlink(missing_ok=True)
        raise RestoreError(
            f"La base restaurada no pasó la verificación (integrity_check={integrity!r}, "
            f"quick_check={quick!r}); no se dejó ningún archivo a medio restaurar."
        )
    return target


def _cli_backup(args: argparse.Namespace) -> int:
    result = backup_database(args.source, args.backup_dir, label=args.label, keep=args.keep)
    print(f"OK backup={result.path} sha256={result.sha256} schema_version={result.schema_version}")
    print(f"     tablas={result.table_counts}")
    if result.pruned:
        print(f"     podados por retención ({len(result.pruned)}): {[p.name for p in result.pruned]}")
    return 0


def _cli_verify(args: argparse.Namespace) -> int:
    result = verify_backup(args.backup_path)
    status = "OK" if result.ok else "ERROR"
    print(f"{status} integrity_check={result.integrity_check} quick_check={result.quick_check} "
          f"sha256_matches_manifest={result.sha256_matches_manifest} {result.detail}")
    return 0 if result.ok else 2


def _cli_restore(args: argparse.Namespace) -> int:
    target = restore_backup(args.backup_path, args.destination_dir, verify=not args.skip_verify)
    print(f"OK restaurado en {target}")
    print("     Este archivo NO sustituyó ninguna base en uso: revíselo y conmútelo manualmente "
          "(sección 9 — ver deploy/windows/restore-sqlite.ps1).")
    return 0


def _cli_list(args: argparse.Namespace) -> int:
    for path in list_backups(args.backup_dir, args.prefix):
        print(path)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Backup/restore de SQLite del Trading Signal Bot (Fase 7)")
    subparsers = parser.add_subparsers(dest="command", required=True)

    backup_parser = subparsers.add_parser("backup", help="Crea un backup verificado")
    backup_parser.add_argument("--source", required=True)
    backup_parser.add_argument("--backup-dir", required=True, dest="backup_dir")
    backup_parser.add_argument("--label", default=None)
    backup_parser.add_argument("--keep", type=int, default=14)
    backup_parser.set_defaults(func=_cli_backup)

    verify_parser = subparsers.add_parser("verify", help="Verifica un backup existente")
    verify_parser.add_argument("--backup-path", required=True, dest="backup_path")
    verify_parser.set_defaults(func=_cli_verify)

    restore_parser = subparsers.add_parser("restore", help="Restaura un backup a un archivo nuevo (nunca in situ)")
    restore_parser.add_argument("--backup-path", required=True, dest="backup_path")
    restore_parser.add_argument("--destination-dir", required=True, dest="destination_dir")
    restore_parser.add_argument("--skip-verify", action="store_true")
    restore_parser.set_defaults(func=_cli_restore)

    list_parser = subparsers.add_parser("list", help="Lista los backups existentes")
    list_parser.add_argument("--backup-dir", required=True, dest="backup_dir")
    list_parser.add_argument("--prefix", required=True)
    list_parser.set_defaults(func=_cli_list)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (BackupError, RestoreError) as exc:
        print(f"ERROR {exc}")
        return 2


if __name__ == "__main__":  # pragma: no cover - exercised via the public functions in tests
    raise SystemExit(main())
