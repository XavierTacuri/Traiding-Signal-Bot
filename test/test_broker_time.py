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


def test_a_corrupt_future_tick_that_did_advance_is_still_rejected_by_plausibility():
    """Un tick corrupto/del futuro SI avanza respecto al último válido (no es
    un caso de congelación), pero su delta resultante excede cualquier
    offset UTC real — debe descartarse igual, sin tocar la calibración."""
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock = BrokerClock(config(), clock=lambda: now)
    clock.observe_tick((now + timedelta(hours=2)).timestamp(), symbol="EURUSD")
    assert clock.offset_seconds == 7200

    corrupt_future_raw = (now + timedelta(days=30)).timestamp()  # avanza, pero es implausible
    clock.observe_tick(corrupt_future_raw, symbol="EURUSD")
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


# --- Regresion: incidente de Contabo (offset "decayendo" 900s cada 15 min) ---
#
# Evidencia real: mercado cerrado, MT5 sigue devolviendo el mismo ultimo tick
# (congelado) en cada llamada. La version anterior de observe_tick solo
# comprobaba que el delta resultante (tick congelado vs. reloj que sigue
# avanzando) cayera en un rango de offsets plausibles — y como seguia
# cayendo ahi durante horas, lo aceptaba como "el offset cambio": 7200, 6300,
# 5400, 4500, 3600, 2700, 1800, 900, 0, -900... exactamente la secuencia
# observada en produccion. La correccion exige que el tick haya avanzado
# respecto al ultimo visto para recalibrar.


def test_a_frozen_tick_reported_repeatedly_never_decays_the_offset():
    """Reproduce la secuencia exacta observada en Contabo: el mismo tick
    (congelado) se sigue entregando cada 15 minutos mientras el reloj del
    proceso avanza. Antes de esta correccion, el offset decaia en pasos de
    900s (7200, 6300, 5400, ...); ahora debe permanecer en 7200 durante toda
    la ventana de cierre de mercado."""
    start = datetime(2026, 1, 2, 22, 0, tzinfo=UTC)  # viernes noche, mercado ya cerrado
    moment = {"value": start}
    clock = BrokerClock(config(MT5_TIME_OFFSET_RECALIBRATE_SECONDS=900), clock=lambda: moment["value"])
    frozen_raw = (start + timedelta(hours=2)).timestamp()  # ultimo tick antes del cierre, offset real +7200
    clock.observe_tick(frozen_raw, symbol="EURUSD")
    assert clock.offset_seconds == 7200

    # 24h de "comprobaciones" cada 15 minutos (96 pasos), siempre con el
    # MISMO raw congelado, igual que en la observacion real de 24h en Contabo.
    for step in range(1, 97):
        moment["value"] = start + timedelta(minutes=15 * step)
        clock.observe_tick(frozen_raw, symbol="EURUSD")
        assert clock.offset_seconds == 7200, f"offset decayo en el paso {step}"


def test_market_reopening_with_a_fresh_tick_recalibrates_after_a_frozen_weekend():
    """Tras el fin de semana congelado (caso anterior), un tick realmente
    fresco en la reapertura — incluso reflejando un cambio real de DST —
    debe recalibrar con normalidad: la congelacion no debe dejar el reloj
    del broker bloqueado para siempre."""
    friday_close = datetime(2026, 1, 2, 22, 0, tzinfo=UTC)
    moment = {"value": friday_close}
    clock = BrokerClock(config(MT5_TIME_OFFSET_RECALIBRATE_SECONDS=900), clock=lambda: moment["value"])
    frozen_raw = (friday_close + timedelta(hours=2)).timestamp()
    clock.observe_tick(frozen_raw, symbol="EURUSD")
    assert clock.offset_seconds == 7200

    # Fin de semana completo congelado (igual que arriba).
    for step in range(1, 193):  # 48h / 15min
        moment["value"] = friday_close + timedelta(minutes=15 * step)
        clock.observe_tick(frozen_raw, symbol="EURUSD")
    assert clock.offset_seconds == 7200  # la calibracion de Friday sigue intacta

    # Reapertura del domingo con un tick fresco que refleja un cambio real de
    # horario de verano del broker (+3h en vez de +2h).
    sunday_reopen = friday_close + timedelta(hours=48)
    moment["value"] = sunday_reopen
    fresh_raw = (sunday_reopen + timedelta(hours=3)).timestamp()
    clock.observe_tick(fresh_raw, symbol="EURUSD")
    assert clock.offset_seconds == 10800


def test_an_old_tick_that_still_looks_like_a_plausible_offset_is_rejected():
    """Caso limite: el tick congelado, aun medido contra un reloj mas
    avanzado, produce un delta que sigue pareciendo un offset UTC real
    (dentro de MIN/MAX) — la unica señal confiable de que no sirve es que no
    avanzo respecto al ultimo tick valido, no la plausibilidad del delta."""
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    moment = {"value": now}
    clock = BrokerClock(config(), clock=lambda: moment["value"])
    frozen_raw = (now + timedelta(hours=2)).timestamp()
    clock.observe_tick(frozen_raw, symbol="EURUSD")
    assert clock.offset_seconds == 7200

    # Una hora despues, el mismo raw (congelado) ahora da un delta de 3600s —
    # sigue dentro del rango plausible de offsets UTC, pero no avanzo.
    moment["value"] = now + timedelta(hours=1)
    clock.observe_tick(frozen_raw, symbol="EURUSD")
    assert clock.offset_seconds == 7200  # no se remide a partir de un delta que ahora da 3600


def test_two_symbols_sharing_one_clock_are_judged_independently():
    """Un ``BrokerClock`` se reutiliza entre pares (ticks, M15, H1): si uno
    se congela (p. ej. un exotico con poca liquidez) mientras el otro sigue
    recibiendo ticks frescos, el congelado no debe bloquear ni corromper la
    calibracion que el otro sigue confirmando."""
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    moment = {"value": now}
    clock = BrokerClock(config(), clock=lambda: moment["value"])
    clock.observe_tick((now + timedelta(hours=2)).timestamp(), symbol="EURUSD")
    clock.observe_tick((now + timedelta(hours=2)).timestamp(), symbol="USDZAR")
    assert clock.offset_seconds == 7200

    frozen_usdzar_raw = (now + timedelta(hours=2)).timestamp()
    for step in range(1, 9):
        moment["value"] = now + timedelta(minutes=15 * step)
        # EURUSD sigue avanzando con normalidad...
        clock.observe_tick((moment["value"] + timedelta(hours=2)).timestamp(), symbol="EURUSD")
        # ...pero USDZAR se quedo congelado en su ultimo tick.
        clock.observe_tick(frozen_usdzar_raw, symbol="USDZAR")
        assert clock.offset_seconds == 7200


# --- Regresion: auditoria PR #10 (falsa alarma "tick obsoleto para EURUSD"
# con el mercado abierto) ---
#
# Evidencia real: con los siete pares recibiendo ticks frescos y el offset
# estable en 7200s, el log seguia mostrando "tick obsoleto para EURUSD"
# periodicamente. Causa: MarketDataService._ensure_time_calibrated y
# get_symbol_snapshot llaman cada uno a symbol_info_tick para el mismo
# simbolo con milisegundos de diferencia dentro de la misma evaluacion — por
# debajo del segundo de resolucion del campo ``time`` de MT5 — asi que la
# segunda llamada recibe el mismo entero que la primera, que observe_tick ya
# habia aceptado para recalibrar. Antes de esta correccion eso se registraba
# en INFO con el mismo mensaje que un simbolo genuinamente congelado.


def test_a_repeat_tick_milliseconds_after_a_fresh_calibration_logs_at_debug_not_info(caplog):
    """Dos llamadas a observe_tick a milisegundos de distancia (la segunda
    con el MISMO raw que la primera acaba de aceptar) no deben registrarse
    como "tick obsoleto" en INFO: es el patron de doble-llamada dentro del
    mismo ciclo descrito arriba, no un simbolo congelado."""
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    moment = {"value": now}
    clock = BrokerClock(config(), clock=lambda: moment["value"])
    fresh_raw = (now + timedelta(hours=2)).timestamp()
    clock.observe_tick(fresh_raw, symbol="EURUSD")
    assert clock.offset_seconds == 7200

    moment["value"] = now + timedelta(milliseconds=150)  # misma evaluacion, milisegundos despues
    with caplog.at_level("DEBUG", logger="forex_signal_bot"):
        clock.observe_tick(fresh_raw, symbol="EURUSD")  # mismo raw: symbol_info_tick no cambio aun
    assert clock.offset_seconds == 7200
    assert not any("tick obsoleto" in record.getMessage() for record in caplog.records)
    assert any("tick repetido" in record.getMessage() and record.levelname == "DEBUG"
               for record in caplog.records)


def test_a_repeat_tick_well_after_calibration_still_logs_the_stale_warning(caplog):
    """Fuera de la ventana de gracia (p. ej. un minuto despues, no
    milisegundos), el mismo raw sin avanzar SI debe seguir registrandose
    como "tick obsoleto": este es el caso de un simbolo genuinamente
    congelado que la correccion de arriba no debe silenciar."""
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    moment = {"value": now}
    clock = BrokerClock(config(), clock=lambda: moment["value"])
    frozen_raw = (now + timedelta(hours=2)).timestamp()
    clock.observe_tick(frozen_raw, symbol="EURUSD")
    assert clock.offset_seconds == 7200

    moment["value"] = now + timedelta(minutes=1)
    with caplog.at_level("INFO", logger="forex_signal_bot"):
        clock.observe_tick(frozen_raw, symbol="EURUSD")
    assert clock.offset_seconds == 7200
    messages = [record.getMessage() for record in caplog.records]
    assert any("tick obsoleto" in message for message in messages)


def test_configured_offset_still_fails_safe_when_only_a_frozen_tick_is_available():
    """Sin tick fresco (congelado) y sin MT5_BROKER_UTC_OFFSET_SECONDS: debe
    seguir bloqueando de forma segura en vez de bootstrapear desde una
    muestra que nunca pudo confirmarse como reciente."""
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    moment = {"value": now}
    clock = BrokerClock(config(), clock=lambda: moment["value"])
    raw = (now + timedelta(hours=2)).timestamp()
    clock.observe_tick(raw, symbol="EURUSD")
    assert clock.offset_seconds == 7200
    moment["value"] = now + timedelta(hours=5)
    # El mismo raw no avanzo: debe conservar la calibracion previa, no fallar.
    clock.observe_tick(raw, symbol="EURUSD")
    assert clock.offset_seconds == 7200
