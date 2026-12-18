"""Fase 8: BrokerClock — normalización del reloj de MT5 (incidente de
desfase +7200s en ticks/velas M15/H1 bajo Wine/Linux).

Ver app/services/broker_time.py para el diseño completo y
docs/mt5-time-normalization.md para el informe del incidente.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.core.config import Settings
from app.services.broker_time import BrokerClock, BrokerClockError


def config(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def test_measures_offset_from_a_live_tick_matching_true_utc():
    """Caso base: el reloj del broker coincide con UTC (offset 0)."""
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock = BrokerClock(config(), clock=lambda: now)
    clock.observe_tick(now.timestamp())
    assert clock.offset_seconds == 0
    assert clock.to_utc(now.timestamp()) == now


def test_measures_a_utc_plus_2_offset_like_the_production_incident():
    """El incidente real: MT5 reporta la hora 7200s (+2h) adelantada."""
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    broker_reported = now + timedelta(hours=2)
    clock = BrokerClock(config(), clock=lambda: now)
    clock.observe_tick(broker_reported.timestamp())
    assert clock.offset_seconds == 7200
    # Una vela cerrada 30 minutos antes, en el mismo reloj del broker:
    bar_raw = (broker_reported - timedelta(minutes=30)).timestamp()
    assert clock.to_utc(bar_raw) == now - timedelta(minutes=30)


def test_measures_a_utc_plus_3_offset_not_hardcoded_to_plus_2():
    """El offset no está fijado a 7200s: otro broker con +3h también se mide
    correctamente, sin ningún cambio de código."""
    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    broker_reported = now + timedelta(hours=3)
    clock = BrokerClock(config(), clock=lambda: now)
    clock.observe_tick(broker_reported.timestamp())
    assert clock.offset_seconds == 10800


def test_offset_self_corrects_across_a_dst_transition_on_recalibration():
    """Sin tocar configuración: una recalibración después del cambio de
    horario de verano mide el nuevo offset por sí sola."""
    before_dst = datetime(2026, 3, 29, 0, 0, tzinfo=UTC)
    clock = BrokerClock(config(), clock=lambda: before_dst)
    clock.observe_tick((before_dst + timedelta(hours=2)).timestamp())  # UTC+2 (invierno)
    assert clock.offset_seconds == 7200

    after_dst = datetime(2026, 3, 30, 3, 0, tzinfo=UTC)
    clock = BrokerClock(config(), clock=lambda: after_dst)
    clock.observe_tick((after_dst + timedelta(hours=3)).timestamp())  # UTC+3 (verano)
    assert clock.offset_seconds == 10800


def test_rounds_measured_offset_to_the_nearest_quarter_hour():
    """Absorbe la latencia normal de red/publicación sin tratarla como un
    cambio real de offset."""
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    broker_reported = now + timedelta(hours=2, seconds=3)  # +3s de latencia
    clock = BrokerClock(config(), clock=lambda: now)
    clock.observe_tick(broker_reported.timestamp())
    assert clock.offset_seconds == 7200


def test_an_implausible_stale_sample_is_ignored_not_treated_as_a_new_offset():
    """Fin de semana: el último tick queda congelado desde el viernes y su
    delta aparente (~días) excede cualquier offset UTC real — debe
    descartarse en vez de corromper la calibración vigente."""
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock = BrokerClock(config(), clock=lambda: now)
    clock.observe_tick((now + timedelta(hours=2)).timestamp())
    assert clock.offset_seconds == 7200

    frozen_friday_tick = now - timedelta(days=2)  # tick de hace 2 días, no actual
    clock.observe_tick(frozen_friday_tick.timestamp())
    assert clock.offset_seconds == 7200  # calibración previa intacta


def test_fails_safe_when_no_calibration_exists_and_no_tick_is_available():
    """Primer arranque sin tick plausible y sin MT5_BROKER_UTC_OFFSET_SECONDS
    configurado: nunca se asume un offset, se bloquea de forma segura."""
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock = BrokerClock(config(), clock=lambda: now)
    with pytest.raises(BrokerClockError):
        clock.observe_tick((now - timedelta(days=3)).timestamp())
    assert not clock.is_calibrated


def test_to_utc_raises_when_not_yet_calibrated():
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock = BrokerClock(config(), clock=lambda: now)
    with pytest.raises(BrokerClockError):
        clock.to_utc(now.timestamp())


def test_to_utc_rejects_a_future_timestamp_beyond_tolerance():
    """Un timestamp que, ya normalizado, queda en el futuro se trata como
    inválido en vez de aceptarse (offset mal calibrado o dato corrupto)."""
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock = BrokerClock(config(MT5_MAX_FUTURE_SKEW_SECONDS=60), clock=lambda: now)
    clock.observe_tick(now.timestamp())  # offset 0
    future_raw = (now + timedelta(minutes=5)).timestamp()
    with pytest.raises(BrokerClockError, match="futuro"):
        clock.to_utc(future_raw)


def test_to_utc_accepts_a_timestamp_within_the_future_skew_tolerance():
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock = BrokerClock(config(MT5_MAX_FUTURE_SKEW_SECONDS=60), clock=lambda: now)
    clock.observe_tick(now.timestamp())
    slightly_future = (now + timedelta(seconds=30)).timestamp()
    assert clock.to_utc(slightly_future) == now + timedelta(seconds=30)


def test_converting_the_same_raw_value_twice_never_compounds_the_offset():
    """Evita la doble normalización: aplicar ``to_utc`` dos veces sobre el
    MISMO valor crudo (el único uso soportado) siempre da el mismo
    resultado — el offset nunca se acumula entre llamadas."""
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock = BrokerClock(config(), clock=lambda: now)
    clock.observe_tick((now + timedelta(hours=2)).timestamp())
    raw = (now + timedelta(hours=2) - timedelta(minutes=10)).timestamp()
    assert clock.to_utc(raw) == clock.to_utc(raw) == now - timedelta(minutes=10)


def test_configured_offset_is_used_without_requiring_any_live_tick():
    """Un offset fijado manualmente permite operar incluso antes de que haya
    un tick disponible para calibrar (p. ej. arranque en fin de semana)."""
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock = BrokerClock(config(MT5_BROKER_UTC_OFFSET_SECONDS=7200), clock=lambda: now)
    assert clock.is_calibrated
    assert clock.offset_seconds == 7200
    assert clock.to_utc((now + timedelta(hours=2)).timestamp()) == now


def test_configured_offset_is_still_cross_checked_against_live_measurements():
    """Un valor fijado manualmente que quedó desactualizado tras un cambio de
    horario de verano se detecta en vez de aplicarse ciegamente."""
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    # Configurado con el offset de invierno (+2h) pero el broker ya cambió a verano (+3h).
    clock = BrokerClock(
        config(MT5_BROKER_UTC_OFFSET_SECONDS=7200, MT5_BROKER_UTC_OFFSET_TOLERANCE_SECONDS=1800),
        clock=lambda: now,
    )
    with pytest.raises(BrokerClockError, match="difiere"):
        clock.observe_tick((now + timedelta(hours=3)).timestamp())


def test_configured_offset_tolerates_small_measurement_noise():
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock = BrokerClock(
        config(MT5_BROKER_UTC_OFFSET_SECONDS=7200, MT5_BROKER_UTC_OFFSET_TOLERANCE_SECONDS=1800),
        clock=lambda: now,
    )
    clock.observe_tick((now + timedelta(hours=2, seconds=4)).timestamp())
    assert clock.offset_seconds == 7200  # el configurado sigue siendo el autoritativo


def test_needs_recalibration_is_true_until_first_successful_calibration():
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock = BrokerClock(config(), clock=lambda: now)
    assert clock.needs_recalibration() is True
    clock.observe_tick(now.timestamp())
    assert clock.needs_recalibration() is False


def test_needs_recalibration_becomes_true_again_after_the_configured_interval():
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    moment = {"value": now}
    clock = BrokerClock(config(MT5_TIME_OFFSET_RECALIBRATE_SECONDS=300), clock=lambda: moment["value"])
    clock.observe_tick(now.timestamp())
    assert clock.needs_recalibration() is False
    moment["value"] = now + timedelta(seconds=301)
    assert clock.needs_recalibration() is True
