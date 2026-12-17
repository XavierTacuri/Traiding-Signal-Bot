"""Fase 8: file-based stop request for the worker running under Wine/systemd.

Background (see deploy/linux/README.md for the full write-up): when
``main.py`` runs as a Windows ``python.exe`` process hosted by Wine on
Linux under systemd, ``systemctl stop`` delivers a real Unix SIGTERM to the
PID that hosts that Windows process — but Wine's own runtime consumes that
signal to tear the process down directly, never translating it into a
Windows console-control event. CPython's ``signal.signal(SIGTERM, ...)``
handler (installed in ``main.py``'s ``_run()`` for native Windows/Linux
parity) therefore never fires: systemd still reports ``Result=success``
because the OS process did exit, just never through the ordered-shutdown
path (no "STOPPING" heartbeat, no logged resource release).

A plain file sidesteps that translation entirely. It is readable from both
sides of the Wine boundary with no extra configuration: the worker's
current working directory is set by systemd (``WorkingDirectory=``) to a
normal Linux path, and Wine transparently resolves the Windows process's
relative file I/O against that same CWD — so a relative path like
``ops_state/worker.stop`` resolves to the same inode whether it is created
by a Linux ExecStop script (deploy/linux/stop-worker.sh) or polled by the
Wine-hosted Python process.
"""

from __future__ import annotations

from pathlib import Path


class StopRequest:
    """One sentinel file: written by an external stop script, polled by
    ``main.py``'s own asyncio loop, never touched by a signal handler."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def clear(self) -> None:
        """Remove a request left over from a previous run.

        Must run before anything starts polling ``is_requested()`` — a
        stop file is not drained by the shutdown it triggers until the
        very end of ``main.py``'s ``finally`` block (so an operator can see
        it was honoured right up to that point), so a crash between the
        request and that cleanup, or a copy of the file restored by
        accident, must never cause the next start to shut down
        immediately (section 5: "no permitir solicitudes de parada
        residuales en nuevos arranques").
        """
        self.path.unlink(missing_ok=True)

    def request(self) -> None:
        """Ask for a stop. Idempotent: a retried ExecStop invocation, or
        any other repeated caller, just touches the same file again."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(exist_ok=True)

    def is_requested(self) -> bool:
        return self.path.exists()
