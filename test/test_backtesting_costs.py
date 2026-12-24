"""Costes del backtester: spread, comisión, slippage, huecos y swap."""
import json
import logging
import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pandas as pd
import pytest

from app.schemas.signal_schema import SignalSchema
from app.services.correlation_service import CorrelationService
from backtesting.backtesting import (
    BacktestReport,
    HistoricalData,
    SignalCandidate,
    build_parser,
    main,
    mt5_swap_rates,
    plan_trade,
    simulate_trade_events,
    validate_arguments,
)
from backtesting.costs import (
    NO_COSTS,
    CostModel,
    SwapRates,
    commission_price,
    load_swap_file,
    swap_nights,
)

SIGNAL_BAR = datetime(2025, 1, 7, 12, 0, tzinfo=UTC)  # martes
END = datetime(2025, 2, 1, tzinfo=UTC)
FLAT = (1.1000, 1.1002, 1.0998)


def plan(direction, *candles, costs=None, spread=10, pair="EURUSD", minutes=15, **kwargs):
    """Riesgo de 100 puntos (10 pips) y objetivo de 2R desde 1.10000."""
    sign = 1 if direction == "BUY" else -1
    rows = [(1.1, 1.1, 1.1), *candles]
    lower = pd.DataFrame({
        "time": [pd.Timestamp(SIGNAL_BAR + timedelta(minutes=minutes * i)) for i in range(len(rows))],
        "open": [r[0] for r in rows], "high": [r[1] for r in rows], "low": [r[2] for r in rows],
        "close": [r[0] for r in rows], "spread": spread})
    signal = SignalSchema(
        pair=pair, signal_type=direction, entry=Decimal("1.10000"),
        stop_loss=Decimal("1.10000") - sign * Decimal("0.00100"),
        take_profit=Decimal("1.10000") + sign * Decimal("0.00200"),
        confidence=.85, score=85, risk_reward_ratio=Decimal(2), bar_time=SIGNAL_BAR)
    data = HistoricalData(pair, pair, lower, lower, Decimal("0.00001"), 5)
    candidate = SignalCandidate(signal, data, 0, None, spread, spread * 0.00001)
    return plan_trade(candidate, END, costs=costs or CostModel(), **kwargs)


@pytest.mark.parametrize(("direction", "candle", "gross", "net"), [
    ("BUY", (1.1000, 1.1025, 1.0995), 2.0, 1.9),
    ("BUY", (1.1000, 1.1005, 1.0985), -1.0, -1.1),
    # En ventas SL y TP son precios ask: el neto es el planificado y el bid de
    # salida queda un spread por debajo.
    ("SELL", (1.1000, 1.1005, 1.0975), 2.1, 2.0),
    ("SELL", (1.1000, 1.1015, 1.0995), -0.9, -1.0),
])
def test_spread_is_paid_once(direction, candle, gross, net):
    result = plan(direction, candle)
    assert result.result_r == pytest.approx(net)
    assert result.costs.spread_r == pytest.approx(0.1)
    assert result.result_r + result.costs.total_r == pytest.approx(gross)


def test_sell_levels_trigger_on_ask():
    # El bid llega a 1.10095 (stop 1.10100): solo salta al sumar el spread.
    assert plan("SELL", (1.1000, 1.10095, 1.0998)).exit_reason == "STOP_LOSS"
    assert plan("SELL", (1.1000, 1.10095, 1.0998), spread=2).exit_reason == "OPEN"
    # El bid toca 1.09800, pero el ask se queda en 1.09810.
    assert plan("SELL", (1.1000, 1.1002, 1.0980)).exit_reason == "OPEN"
    assert plan("BUY", (1.1000, 1.1002, 1.09905)).exit_reason == "OPEN"


def test_missing_bar_spread_uses_fixed_then_default():
    candle = (1.1000, 1.1002, 1.0975)
    for missing in (0, math.nan):
        assert plan("SELL", candle, spread=missing, default_spread_points=20).costs.spread_r == pytest.approx(0.2)
        assert plan("SELL", candle, spread=missing, fixed_spread_points=5,
                    default_spread_points=20).costs.spread_r == pytest.approx(0.05)


def test_spread_multiplier_scales_only_what_is_paid():
    result = plan("BUY", (1.1000, 1.1025, 1.0995), costs=CostModel(spread_multiplier=3))
    assert result.result_r == pytest.approx(1.7)
    assert result.candidate.spread_points == 10


def test_slippage_hits_entry_and_stop_but_not_target():
    costs = CostModel(slippage_points=5)
    stopped = plan("BUY", (1.1000, 1.1005, 1.0985), costs=costs, spread=10)
    assert stopped.costs.slippage_r == pytest.approx(0.10)
    assert stopped.exit_price == pytest.approx(1.09895)
    won = plan("BUY", (1.1000, 1.1025, 1.0995), costs=costs, spread=10)
    assert won.costs.slippage_r == pytest.approx(0.05)
    assert won.exit_price == pytest.approx(1.102)


@pytest.mark.parametrize(("direction", "candle", "exit_price", "net"), [
    ("BUY", (1.0980, 1.0985, 1.0975), 1.0980, -2.1),
    ("SELL", (1.1020, 1.1025, 1.1015), 1.1021, -2.1),
])
def test_gap_through_stop_fills_at_the_open(direction, candle, exit_price, net):
    result = plan(direction, candle)
    assert result.exit_reason == "STOP_LOSS"
    assert result.exit_price == pytest.approx(exit_price)
    assert result.result_r == pytest.approx(net)
    assert result.costs.slippage_r == pytest.approx(1.1 if direction == "SELL" else 1.0)


def test_commission_is_converted_to_the_quote_currency():
    assert commission_price("EURUSD", 1.1, 7) == pytest.approx(0.00007)
    assert commission_price("USDJPY", 150, 7) == pytest.approx(0.0105)
    with pytest.raises(ValueError, match="EURGBP"):
        commission_price("EURGBP", 0.85, 7)
    result = plan("BUY", (1.1000, 1.1025, 1.0995), costs=CostModel(commission_per_lot=7))
    assert result.costs.commission_r == pytest.approx(0.07)
    assert result.result_r == pytest.approx(1.83)


@pytest.mark.parametrize(("start", "end", "nights"), [
    ("2025-01-07T12:00", "2025-01-07T23:59", 0),
    ("2025-01-07T12:00", "2025-01-08T00:00", 1),   # martes
    ("2025-01-08T12:00", "2025-01-09T01:00", 3),   # miércoles, triple
    ("2025-01-10T12:00", "2025-01-13T01:00", 1),   # fin de semana
    ("2025-01-06T12:00", "2025-01-13T12:00", 7),   # semana completa
])
def test_swap_nights(start, end, nights):
    assert swap_nights(datetime.fromisoformat(start), datetime.fromisoformat(end)) == nights


def test_swap_is_charged_or_credited_per_night():
    costs = CostModel(swaps={"EURUSD": SwapRates(-7, 2)})
    buy = plan("BUY", FLAT, (1.1000, 1.1025, 1.0995), minutes=720, costs=costs)
    assert buy.costs.swap_r == pytest.approx(0.07)
    assert buy.result_r == pytest.approx(1.83)
    sell = plan("SELL", FLAT, (1.1000, 1.1005, 1.0975), minutes=720, costs=costs)
    assert sell.costs.swap_r == pytest.approx(-0.02)
    assert sell.result_r == pytest.approx(2.02)


def test_mt5_swap_rates(caplog):
    points = SimpleNamespace(swap_mode=1, swap_long=-7.2, swap_short=2.1, swap_rollover3days=3)
    assert mt5_swap_rates(points, "EURUSD") == SwapRates(-7.2, 2.1, 2)
    assert mt5_swap_rates(SimpleNamespace(), "EURUSD") == SwapRates()
    with caplog.at_level(logging.WARNING):
        assert mt5_swap_rates(SimpleNamespace(swap_mode=3, swap_long=-1, swap_short=-1), "X") == SwapRates()
    assert "swap_mode 3" in caplog.text


def test_swap_file(tmp_path):
    path = tmp_path / "swap.json"
    path.write_text(json.dumps({"eurusd": {"long": -7.2, "short": 2.1}}), encoding="utf-8")
    assert load_swap_file(path) == {"EURUSD": SwapRates(-7.2, 2.1)}
    for invalid in ("[]", "{", '{"EURUSD": {"long": 1}}', '{"EURUSD": {"long": NaN, "short": 1}}'):
        path.write_text(invalid, encoding="utf-8")
        with pytest.raises(ValueError, match="swap inválido"):
            load_swap_file(path)


def test_no_costs_reproduces_the_previous_engine():
    # Mismo caso que con costes sería un stop por ask y un hueco: aquí -1R exacto.
    assert plan("SELL", (1.1000, 1.10095, 1.0998), costs=NO_COSTS).exit_reason == "OPEN"
    result = plan("BUY", (1.0980, 1.0985, 1.0975), costs=NO_COSTS)
    assert (result.result_r, result.exit_price, result.costs.total_r) == (-1.0, 1.099, 0)


def test_net_result_reaches_balance_and_metrics():
    report = BacktestReport(SIGNAL_BAR, END, ["EURUSD"], 10_000, 10_000)
    simulate_trade_events([plan("BUY", (1.1000, 1.1025, 1.0995), costs=CostModel(commission_per_lot=7))],
                          report, 1, CorrelationService(), 1)
    metrics = report.metrics()
    assert report.trades[0].gross_r == pytest.approx(2.0)
    assert report.final_balance == pytest.approx(10_183)
    assert metrics["total_r"] == metrics["costs"]["net_total_r"] == pytest.approx(1.83)
    assert metrics["costs"]["gross_total_r"] == pytest.approx(2.0)
    assert metrics["costs"]["total_cost_r"] == pytest.approx(0.17)


BASE_ARGS = ["--source", "csv", "--csv-directory", "x", "--pairs", "EURUSD",
             "--start", "2025-01-01", "--end", "2025-01-02"]


@pytest.mark.parametrize("extra", [
    ["--commission-per-lot", "-1"], ["--slippage-points", "nan"], ["--spread-multiplier", "-2"],
    ["--no-costs", "--commission-per-lot", "7"], ["--no-costs", "--spread-multiplier", "2"],
])
def test_invalid_cost_arguments(extra):
    with pytest.raises(ValueError):
        validate_arguments(build_parser().parse_args(BASE_ARGS + extra))


def test_cli_warns_about_unknown_costs(tmp_path, caplog):
    arguments = [str(tmp_path) if item == "x" else item for item in BASE_ARGS]
    with caplog.at_level(logging.WARNING):
        assert main(arguments) == 1  # sin CSV; los avisos salen antes de cargar
    assert "Comisión no indicada" in caplog.text and "Sin swap para EURUSD" in caplog.text


def test_cost_model_rejects_invalid_values():
    with pytest.raises(ValueError, match="slippage_points"):
        CostModel(slippage_points=-1)
