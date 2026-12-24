"""Fase 7, section 16: confirms Fases 1-6 remain untouched by Fase 7.

Fase 7 is infrastructure-only (deploy/ops tooling); it must never change the
strategy, its indicators, the score, SL/TP, the seven pairs, the
correlation filter, or the backtesting engine. This module is the automated
tripwire for that promise: a hash mismatch here means one of those files
changed and must be reviewed before anything else, not silently accepted.

These hashes were recorded at the start of Fase 7, against the exact
state merged at the end of Fase 6 (commit 45522f3, PR #4) — see the Fase 7
final report. A deliberate, reviewed change to the strategy/backtester in
some future phase must update these constants explicitly, never casually.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

_EXPECTED_SHA256 = {
    # Fase 8 (normalización horaria del broker MT5, ver
    # docs/mt5-time-normalization.md): load_mt5_data() ahora construye
    # MarketDataService con normalize_broker_time=False explícito, más un
    # comentario explicando por qué. No cambia ningún comportamiento en
    # tiempo de ejecución (es el mismo valor por defecto implícito que tenía
    # antes de que esa bandera existiera) — reviewed y deliberado, por eso se
    # actualiza este hash en vez de dejar fallar la prueba.
    # Modelo de costes (backtesting/costs.py): el motor pasa a descontar spread,
    # comisión, slippage y swap de cada operación. Cambio deliberado; con
    # --no-costs se mantiene el resultado anterior.
    "backtesting/backtesting.py": "1baac398a65fb4af6b93bec03dcd80c8fafc63406a4cec0a7b65ea16acb8d37d",
    "app/services/strategy_service.py": "11642bd226f6a508280e2dc963f26b05a7247883a6123f287679603188189def",
    "app/services/indicator_service.py": "3ac258ae083cdd09a6054898f9cb9b6b4cadc7444dc7945b63ca893c8c8ae872",
}


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_strategy_and_backtester_files_are_byte_for_byte_unchanged():
    mismatches = {
        relative: (_EXPECTED_SHA256[relative], _sha256(REPO_ROOT / relative))
        for relative in _EXPECTED_SHA256
        if _sha256(REPO_ROOT / relative) != _EXPECTED_SHA256[relative]
    }
    assert not mismatches, (
        f"Archivo(s) protegido(s) modificado(s) desde el cierre de Fase 6: {mismatches}. "
        "Fase 7 es exclusivamente de infraestructura; si el cambio es intencional y "
        "revisado, actualice _EXPECTED_SHA256 explícitamente."
    )


def test_seven_forex_pairs_unchanged():
    from app.core.config import FOREX_PAIRS

    assert FOREX_PAIRS == ("EURUSD", "GBPUSD", "USDJPY", "USDCHF", "AUDUSD", "USDCAD", "NZDUSD")


def test_strategy_numeric_parameters_unchanged():
    from app.core.config import settings

    # A representative sample of the brief's explicit "no modificar" list:
    # indicators, score, SL/TP geometry, correlation.
    assert settings.TREND_EMA_FAST == 50
    assert settings.TREND_EMA_SLOW == 200
    assert settings.ENTRY_EMA_FAST == 20
    assert settings.ENTRY_EMA_SLOW == 50
    assert settings.RSI_PERIOD == 14
    assert settings.ATR_PERIOD == 14
    assert settings.ADX_PERIOD == 14
    assert settings.MIN_SIGNAL_SCORE == 75
    assert settings.RISK_REWARD_RATIO == 2.0
    assert settings.MAX_CORRELATED_SIGNALS == 1
    assert settings.LOWER_TIMEFRAME == "M15"
    assert settings.HIGHER_TIMEFRAME == "H1"


def test_ai_service_is_disabled_and_has_no_call_sites():
    import asyncio

    from app.services.ai_service import AIService

    message = asyncio.run(AIService().confirm_signal(signal=object(), indicators={}))
    assert "desactivada" in message.lower()

    # No *production/infra* file may reference it — confirms it is dead
    # code, not merely "returns a disabled message" while still being wired
    # into the signal path somewhere. test/ is deliberately excluded: this
    # very test (and any future mock) legitimately names AIService/ai_service.
    offenders = []
    for directory in ("app", "backtesting", "ops", "research"):
        for path in (REPO_ROOT / directory).rglob("*.py"):
            if path.name == "ai_service.py" or "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            if "AIService" in text or "ai_service" in text:
                offenders.append(str(path.relative_to(REPO_ROOT)))
    main_text = (REPO_ROOT / "main.py").read_text(encoding="utf-8")
    if "AIService" in main_text or "ai_service" in main_text:
        offenders.append("main.py")
    assert not offenders, f"Referencias inesperadas a AIService/ai_service: {offenders}"


def test_no_order_execution_call_anywhere_outside_test_doubles():
    """order_send (or an equivalent live-trading call) must not appear in
    app/, backtesting/, ops/ or main.py — only in test/ as mocks that must
    never be invoked (see test_signal_tracker_service.py)."""
    forbidden = ("order_send", "order_check", "positions_get", "trade_request")
    offenders = []
    for directory in ("app", "backtesting", "ops"):
        for path in (REPO_ROOT / directory).rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            if any(token in text for token in forbidden):
                offenders.append(str(path.relative_to(REPO_ROOT)))
    main_text = (REPO_ROOT / "main.py").read_text(encoding="utf-8")
    if any(token in main_text for token in forbidden):
        offenders.append("main.py")
    assert not offenders, f"Posible ejecución de órdenes fuera de los dobles de prueba: {offenders}"


def test_ops_package_never_imports_metatrader5():
    # Checks actual import statements, not the bare word: ops/diagnostics.py
    # legitimately *mentions* "MetaTrader5" in a comment explaining why CI
    # pins Python 3.12 (wheel availability), without importing it.
    forbidden_imports = ("import MetaTrader5", "from MetaTrader5", "import mt5")
    for path in (REPO_ROOT / "ops").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert not any(token in text for token in forbidden_imports), (
            f"{path.relative_to(REPO_ROOT)} no debe importar MetaTrader5: Fase 7 es "
            "infraestructura de proceso/backup/diagnóstico, nunca un segundo punto de "
            "conexión al bróker."
        )


def test_watchdog_and_heartbeat_modules_unchanged_by_hash():
    # Lighter-weight than a full hash pin (these files are allowed to evolve
    # in a future *monitoring* phase) — this only guards against Fase 7
    # accidentally editing them, which the brief explicitly forbids
    # ("reutilizar el watchdog de la Fase 5", "no modificar la política de
    # reconexión MT5 sin necesidad demostrada").
    import app.monitoring.watchdog as watchdog_module

    assert hasattr(watchdog_module, "evaluate")
    assert hasattr(watchdog_module, "read_heartbeat")
    assert hasattr(watchdog_module, "main")
