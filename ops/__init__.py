"""Fase 7 — operational tooling for a future Windows Server deployment.

Everything here is new infrastructure code, independent of ``app/`` (the
production worker), ``backtesting/`` and ``research/``: nothing in this
package is imported by any of those, and nothing in this package imports
``MetaTrader5`` or sends a real Telegram message. It only supervises the
existing worker/watchdog processes, backs up/restores the existing SQLite
file, and reports on existing operational state — it introduces no new
strategy logic, no AI, and no order execution.
"""
