#!/usr/bin/env bash
# Fase 8 — ExecStop for trading-signal-bot-worker.service.
#
# Why this exists: systemd's own SIGTERM, delivered straight to the Unix
# PID ($MAINPID) that Wine uses to host the worker's Windows python.exe
# process, is consumed by Wine's own runtime before it is ever translated
# into a Windows console-control event — CPython's signal.signal(SIGTERM,
# ...) handler in main.py's _run() never fires. systemd still reports
# Result=success (the OS process did exit), but main.py never logged
# STOPPING, never cancelled its tasks, never released MT5 in order. See
# app/core/stop_request.py and deploy/linux/README.md for the full
# write-up.
#
# This script never relies on a signal to ask for the stop: it writes the
# same sentinel file main.py's own asyncio loop polls
# (STOP_REQUEST_FILE, app/core/stop_request.StopRequest), then waits,
# synchronously, for the exact PID systemd gave it ($MAINPID) to exit on
# its own — exactly like deploy/windows/stop-worker.ps1 already does for
# ops.supervisor's sentinel file on Windows.
#
# Never touches wineserver or MT5.exe: this script signals (as a last
# resort, see below) only the one PID it was given, never a search or a
# kill by image name across the whole machine.
#
# Usage: stop-worker.sh <MAINPID>
# Required environment (systemd's Environment=/EnvironmentFile=, see
# trading-signal-bot-worker.service.template):
#   STOP_REQUEST_FILE      path to the sentinel file (must match the
#                           worker's STOP_REQUEST_FILE setting exactly)
# Optional environment:
#   STOP_TIMEOUT_SECONDS    seconds to wait for an ordered exit before the
#                            last-resort fallback below (default 60)
#
# $MAINPID hardening (preventive audit, no incident observed on Contabo):
# systemd can invoke ExecStop with $MAINPID already empty — e.g. the
# worker crashed/exited on its own between systemd noticing and running
# this script — or, in principle, with a value this script must never
# trust blindly. Three distinct outcomes below, all logged, all never
# writing the stop-request sentinel unless a real, live, authorized PID
# was found to act on:
#   1. empty/missing MAINPID  -> nothing to stop; exit 0, no signal, no file.
#   2. malformed/dangerous PID (non-numeric, 0, 1, negative) -> refuse
#      outright; exit 1, no signal, no file. 0 and a bare '-' both mean
#      "this process's/a process group" to kill(1) — never passed through.
#   3. a real but already-dead PID -> unchanged pre-existing behaviour,
#      exit 0, no signal, no file.

set -euo pipefail

PID="${1-}"
STOP_FILE="${STOP_REQUEST_FILE:?STOP_REQUEST_FILE no está definido en el entorno del servicio}"
TIMEOUT="${STOP_TIMEOUT_SECONDS:-60}"

log() { echo "stop-worker: $*"; }

if [ -z "$PID" ]; then
    log "MAINPID vacío (systemd no lo entregó; el proceso probablemente ya había terminado antes de ExecStop). No se enviará ninguna señal ni se creará una solicitud de parada."
    exit 0
fi

case "$PID" in
    *[!0-9]*)
        log "ERROR: PID '$PID' no es un entero positivo válido (no numérico o negativo); se rechaza sin enviar ninguna señal ni tocar el archivo de solicitud."
        exit 1
        ;;
esac

if [ "$PID" -eq 0 ] || [ "$PID" -eq 1 ]; then
    log "ERROR: PID $PID no es un PID de worker autorizado (0 señalizaría el grupo de procesos de este script; 1 es init/systemd). Se rechaza sin enviar ninguna señal."
    exit 1
fi

if ! kill -0 -- "$PID" 2>/dev/null; then
    log "PID $PID ya no existe; nada que detener."
    exit 0
fi

mkdir -p "$(dirname "$STOP_FILE")"
# Idempotent: touching an already-existing request file is a no-op for
# main.py's StopRequest.is_requested() (section 7: "idempotencia de la
# solicitud") — safe even if systemd retries ExecStop.
: > "$STOP_FILE"
log "apagado ordenado solicitado (sentinel: $STOP_FILE, pid: $PID, timeout: ${TIMEOUT}s)"

deadline=$(( $(date +%s) + TIMEOUT ))
while kill -0 -- "$PID" 2>/dev/null; do
    if [ "$(date +%s)" -ge "$deadline" ]; then
        log "PID $PID no confirmó el apagado ordenado en ${TIMEOUT}s."
        break
    fi
    sleep 1
done

if ! kill -0 -- "$PID" 2>/dev/null; then
    log "PID $PID finalizó; apagado ordenado confirmado."
    exit 0
fi

# Last resort, scoped to this exact PID only (never wineserver, never
# MT5.exe, never a cgroup-wide signal) — mirrors deploy/windows/stop-worker.ps1's
# own last-resort Stop-Process. Sending SIGTERM here is NOT expected to be
# graceful (it is the same signal whose lack of translation under Wine is
# this whole phase's root cause) — it is a forced termination, logged as
# such, same as the PowerShell equivalent.
log "intentando SIGTERM solo sobre el PID $PID (nunca wineserver/MT5)..."
kill -TERM -- "$PID" 2>/dev/null || true
sleep 5

if ! kill -0 -- "$PID" 2>/dev/null; then
    log "PID $PID finalizó tras SIGTERM. Revise logs: pudo no completar su apagado ordenado."
    exit 0
fi

log "PID $PID sigue vivo; intentando SIGKILL solo sobre ese PID..."
kill -KILL -- "$PID" 2>/dev/null || true
sleep 2

if kill -0 -- "$PID" 2>/dev/null; then
    log "ERROR: PID $PID sigue vivo tras SIGKILL. Revise el proceso manualmente."
    exit 1
fi

log "PID $PID finalizado a la fuerza. Revise logs antes de reiniciar: el apagado no fue ordenado."
exit 0
