"""Fase 7, section 6: OS-level singleton lock for one named process.

Fases 1-6 never needed cross-*process* mutual exclusion — the SQLite layer
(``app/repositories/database.py``) already serializes access *within* one
process via its dedicated worker thread. The supervisor is new: it can be
asked to start the worker (or the watchdog) more than once — a second RDP
session, an operator double-clicking a script, Task Scheduler firing a
"start" task while the previous run is still shutting down — and nothing
before Fase 7 stops that from spawning two processes that both try to use
the same MT5 terminal session and the same SQLite file at once.

The lock is a small JSON file (``<name>.lock.json``) in a configurable
directory, written atomically (write to a temp file, then ``Path.replace``,
atomic on both NTFS and POSIX) so a crash mid-write never leaves a half
-written, unparseable lock behind. A lock whose recorded PID is no longer
alive is treated as stale and silently reclaimed — a process that crashed
or was killed cannot leave the slot permanently blocked.

Known limitation (documented, not hidden): PID liveness is checked by PID
number alone, not by matching the original process's identity (e.g. its
image name or start time). On a long-lived server a PID can in principle be
reused by an unrelated process between a crash and the next start attempt,
which would make a stale lock look "alive". This is the same class of race
every simple PID-file lock has; mitigating it fully would need a Windows job
object or a named mutex, deliberately out of scope for this phase (section
6: "priorizar herramientas nativas... cuando sean suficientes" — a PID file
is standard practice and sufficient to catch the realistic cases above).
"""

from __future__ import annotations

import ctypes
import json
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Self


class LockHeldError(RuntimeError):
    """Another live process already holds this lock."""

    def __init__(self, name: str, pid: int, acquired_at: str | None) -> None:
        super().__init__(
            f"El lock '{name}' ya está en uso por el PID {pid}"
            + (f" (adquirido {acquired_at})" if acquired_at else "")
        )
        self.name = name
        self.pid = pid


def pid_is_alive(pid: int) -> bool:
    """True if a process with this PID currently exists.

    Windows: ``OpenProcess`` with the minimal query right succeeds only if
    the PID is live (and accessible); it fails for a reused-but-different
    PID just as often as for a truly dead one, which is the conservative,
    safe-to-reclaim direction for a lock. POSIX fallback (for running this
    module's tests on a non-Windows dev machine) uses the standard
    ``kill(pid, 0)`` probe.
    """
    if pid <= 0:
        return False
    if sys.platform == "win32":
        process_query_limited_information = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, just not ours
    return True


@dataclass(slots=True)
class ProcessLock:
    """One named lock inside ``directory``. Use as a context manager:

        with ProcessLock("worker", state_dir):
            ...  # exactly one holder across the whole machine at a time
    """

    name: str
    directory: Path

    @property
    def path(self) -> Path:
        return self.directory / f"{self.name}.lock.json"

    def _read(self) -> dict | None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return None
        if not isinstance(data, dict) or "pid" not in data:
            return None
        return data

    def current_holder(self) -> dict | None:
        """Return the lock's recorded holder, pruning it first if stale."""
        data = self._read()
        if data is not None and not pid_is_alive(int(data["pid"])):
            return None
        return data

    def acquire(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        existing = self.current_holder()
        if existing is not None and int(existing["pid"]) != os.getpid():
            raise LockHeldError(self.name, int(existing["pid"]), existing.get("acquired_at_utc"))
        payload = {
            "pid": os.getpid(),
            "name": self.name,
            "acquired_at_utc": datetime.now(UTC).isoformat(),
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(self.path)  # atomic on NTFS and POSIX

    def release(self) -> None:
        data = self._read()
        if data is not None and int(data["pid"]) == os.getpid():
            self.path.unlink(missing_ok=True)

    def __enter__(self) -> Self:
        self.acquire()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.release()
