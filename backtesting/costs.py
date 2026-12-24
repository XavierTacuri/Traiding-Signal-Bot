"""Costes de ejecución del backtester, expresados en múltiplos de R.

Las velas de MT5 se construyen con precios *bid*. Por eso el spread se paga en
lados distintos según la dirección:

- BUY: se entra al ask (cierre + spread) y se sale al bid. SL y TP se activan
  directamente con el high/low de la vela.
- SELL: se entra al bid y se sale al ask. SL y TP se activan con high/low +
  spread, así que el stop salta antes y el objetivo tarda más.

R es siempre la distancia planificada |entry - stop_loss| de la señal, igual
que en el seguimiento virtual (app/services/tracking_calculations.py). Una
operación que toca su stop puede perder, por tanto, algo más de 1R.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

# Lote estándar de los siete pares Forex que analiza la estrategia.
CONTRACT_SIZE = 100_000
WEDNESDAY = 2


@dataclass(frozen=True, slots=True)
class SwapRates:
    """Swap por noche en puntos, con el signo de MT5: negativo = se paga."""

    long_points: float = 0.0
    short_points: float = 0.0
    triple_weekday: int = WEDNESDAY  # convención de Python: lunes = 0


@dataclass(frozen=True, slots=True)
class CostModel:
    """Supuestos de coste de una ejecución.

    Comisión y slippage valen 0 si no se indican: dependen de la cuenta y no
    pueden deducirse del histórico. ``enabled=False`` reproduce el motor
    anterior, que no descontaba ningún coste.
    """

    enabled: bool = True
    # Multiplica solo el spread que se paga, no el filtro de admisión: permite
    # medir la sensibilidad a costes sobre las mismas señales.
    spread_multiplier: float = 1.0
    # USD por lote, ida y vuelta.
    commission_per_lot: float = 0.0
    # Puntos adversos en cada ejecución a mercado: entrada y stop. El TP es una
    # orden límite y no lo sufre.
    slippage_points: float = 0.0
    swaps: dict[str, SwapRates] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("spread_multiplier", "commission_per_lot", "slippage_points"):
            value = getattr(self, name)
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} debe ser un número finito no negativo")


NO_COSTS = CostModel(enabled=False)


@dataclass(frozen=True, slots=True)
class TradeCosts:
    """Desglose en R; un valor positivo resta. El swap puede ser negativo (abono)."""

    spread_r: float = 0.0
    commission_r: float = 0.0
    slippage_r: float = 0.0
    swap_r: float = 0.0

    @property
    def total_r(self) -> float:
        return self.spread_r + self.commission_r + self.slippage_r + self.swap_r


def commission_price(pair: str, price: float, commission_per_lot: float) -> float:
    """Convierte USD por lote en distancia de precio (divisa cotizada)."""
    per_unit = commission_per_lot / CONTRACT_SIZE
    if pair.endswith("USD"):
        return per_unit
    if pair.startswith("USD"):
        return per_unit * price
    raise ValueError(f"No se puede convertir la comisión en USD para {pair}")


def swap_nights(entry_time: datetime, exit_time: datetime, triple_weekday: int = WEDNESDAY) -> int:
    """Noches de swap entre dos instantes, con cambio de día a medianoche.

    Las velas históricas de MT5 conservan la hora del servidor del bróker, cuya
    medianoche es el rollover. Sábado y domingo no devengan: ya se cobran en la
    noche triple.
    """
    nights = 0
    day = entry_time.date()
    while day < exit_time.date():
        if day.weekday() < 5:
            nights += 3 if day.weekday() == triple_weekday else 1
        day += timedelta(days=1)
    return nights


def load_swap_file(path: Path) -> dict[str, SwapRates]:
    """Lee ``{"EURUSD": {"long": -7.2, "short": 2.1}, ...}`` (puntos por noche)."""
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
        rates = {pair.upper(): SwapRates(float(item["long"]), float(item["short"]))
                 for pair, item in content.items()}
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Archivo de swap inválido ({path}): {exc!r}") from exc
    if not all(math.isfinite(value) for item in rates.values()
               for value in (item.long_points, item.short_points)):
        raise ValueError(f"Archivo de swap inválido ({path}): valores no finitos")
    return rates
