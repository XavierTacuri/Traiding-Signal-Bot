"""Fase 8 (aislamiento SQLite del watchdog): atomic JSON file exchange
across the Wine/Linux boundary.

Generalizes the write-to-temp-then-replace pattern already proven in this
codebase — app/core/stop_request.py's plain sentinel file (reported OK
against the real Contabo VPS per deploy/linux/README.md's validation
checklist) and ops/supervisor.py's ``SupervisorStateStore`` — for the
small JSON payloads app/monitoring/heartbeat_service.py now writes and
app/monitoring/watchdog.py / app/monitoring/daily_summary.py read, instead
of a SQLite table shared between a Wine-hosted writer and a native-Linux
reader (the unresolved cross-VFS WAL/SHM locking risk documented in the
PR #12 compatibility audit).

Writing to a temp file in the SAME directory, then calling
``Path.replace()`` (an atomic rename on the same filesystem, including
under Wine's own file-I/O translation — the same primitive
``stop_request.py`` already relies on), is what makes a torn/partial read
impossible: a reader's single ``read_bytes()`` call always sees either the
complete old file or the complete new one, never a half-written one.
``read_json_atomic`` still refuses anything that fails to parse, purely as
a second line of defence against any other kind of corruption (a
truncated copy made by an external backup tool, disk corruption, a path
that happens to point at an unrelated binary file, ...), not because a
partial write from this module's own writer is actually possible.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger("forex_signal_bot")


def write_json_atomic(path: str | Path, data: dict[str, Any]) -> None:
    """Serializes ``data`` and publishes it atomically at ``path``.

    Never partially visible to a concurrent reader: the ``.tmp`` file lives
    in the same directory as the final path (required for ``replace()`` to
    be an atomic rename rather than a cross-filesystem copy), and is only
    ever exposed at its real name once it is fully written.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(data), encoding="utf-8")
    tmp_path.replace(path)


def read_json_atomic(path: str | Path) -> dict[str, Any] | None:
    """Returns ``None`` for a missing file, anything that isn't valid UTF-8
    JSON, or a JSON value that isn't an object — every caller already
    treats that the same as "no data yet" (a process that hasn't written
    its first snapshot yet), so this never raises for those cases."""
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        logger.warning("No se pudo interpretar %s como JSON; se trata como ausente", path)
        return None
    return data if isinstance(data, dict) else None
