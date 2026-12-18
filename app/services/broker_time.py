"""Fase 8: normalizacion centralizada del reloj de MT5 (incidente de desfase
+7200s en ticks/velas M15/H1 bajo Wine/Linux).

Causa raiz (ver docs/mt5-time-normalization.md para el informe completo):
MT5 expone el campo ``time`` de cada tick y cada vela como "segundos desde
1970-01-01", pero ese entero lo genera el reloj del *servidor de trading* del
broker, no UTC. La mayoria de brokers retail (incluido MetaQuotes-Demo) usan
una zona horaria propia (historicamente EET, UTC+2/+3 con su propio calendario
de horario de verano) para ese reloj. El codigo previo interpretaba ese
entero directamente como epoch UTC (``datetime.fromtimestamp(raw, tz=UTC)`` /
``pd.to_datetime(..., unit="s", utc=True)``), lo que etiqueta hora-local-del-
broker como UTC sin convertir nada: exactamente el desfase constante de
+7200s observado en produccion.

Este modulo es el UNICO lugar del proyecto que debe convertir un epoch crudo
de MT5 a UTC verdadero. ``MarketDataService`` (app/services/market_data_service.py)
lo invoca una sola vez por cada valor crudo, inmediatamente al leerlo de MT5;
todo el resto del sistema (estrategia, tracker, persistencia) solo recibe
``datetime`` ya normalizados y jamas vuelve a aplicarles un offset — por
construccion no hay ningun segundo punto donde se repita la conversion.

El offset nunca se fija en 7200s "porque si": se mide comparando el campo
``time`` de un tick en vivo contra el reloj del propio proceso (sincronizado
por NTP, confirmado por operaciones antes de este cambio), redondeado al
cuarto de hora mas cercano -- la granularidad minima de cualquier huso horario
real -- para absorber la latencia normal de red/publicacion. Al re-medirse
periodicamente, el offset seguido se autoajusta tras un cambio de horario de
verano sin requerir un despliegue ni un cambio de configuracion.

Un ``MT5_BROKER_UTC_OFFSET_SECONDS`` configurado manualmente se usa como
offset autoritativo (por ejemplo si el broker nunca entrega un tick fresco
para calibrar), pero igual se contrasta contra cada medicion en vivo
disponible: si difieren mas alla de la tolerancia configurada, se trata como
un desfase desconocido (ver ``BrokerClockError``) en vez de confiar
ciegamente en un valor que pudo quedar desactualizado tras un cambio de DST.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from app.core.logger import logger

if TYPE_CHECKING:
    from app.core.config import Settings

_BUCKET_SECONDS = 900  # 15 minutos: granularidad minima de cualquier offset UTC real


class BrokerClockError(RuntimeError):
    """El tiempo reportado por MT5 no puede confiarse en este momento.

    Cubre tanto "aun no hay forma de calibrar el offset" como "el offset
    medido en vivo no coincide con el configurado" y "el timestamp resultante
    queda en el futuro mas alla de la tolerancia". En los tres casos la
    respuesta correcta es la misma: no generar ni evaluar señales con ese
    dato, nunca adivinar un offset. app/workers/scanner.py la trata igual que
    StaleMarketDataError/InvalidMarketDataError (rechazo silencioso y
    contabilizado, no una excepcion inesperada).
    """


def _round_to_bucket(seconds: float) -> int:
    return int(round(seconds / _BUCKET_SECONDS) * _BUCKET_SECONDS)


@dataclass(frozen=True, slots=True)
class _Calibration:
    offset_seconds: int
    measured_at: datetime


class BrokerClock:
    """Mide y aplica el offset UTC del reloj del servidor de trading de MT5.

    Una instancia vive dentro de un ``MarketDataService`` y se reutiliza en
    todas sus llamadas, de modo que, dentro de un mismo ciclo de escaneo,
    ticks y velas (M15/H1) se convierten con exactamente el mismo offset
    (consistencia entre ticks/velas/rangos exigida por el diseño Fase 8).
    """

    def __init__(self, config: Settings, *, clock=lambda: datetime.now(UTC)) -> None:
        self.config = config
        self._clock = clock
        configured = config.MT5_BROKER_UTC_OFFSET_SECONDS
        self._calibration: _Calibration | None = (
            _Calibration(configured, clock()) if configured is not None else None
        )

    @property
    def is_calibrated(self) -> bool:
        return self._calibration is not None

    @property
    def offset_seconds(self) -> int:
        """The currently calibrated offset, for callers that need to convert
        many raw values at once (vectorized candle timestamps) without
        paying a Python-level function call per row. Prefer ``to_utc`` for a
        single value — it also enforces the future-timestamp guard."""
        if self._calibration is None:
            raise BrokerClockError("El desfase horario del broker aun no esta calibrado")
        return self._calibration.offset_seconds

    def needs_recalibration(self) -> bool:
        if self._calibration is None:
            return True
        age = (self._clock() - self._calibration.measured_at).total_seconds()
        return age >= self.config.MT5_TIME_OFFSET_RECALIBRATE_SECONDS

    def observe_tick(self, raw_tick_epoch: float) -> None:
        """Alimenta un tick en vivo para (re)calibrar o verificar el offset.

        Una muestra implausible (fuera del rango de offsets UTC reales, p.ej.
        una cotizacion congelada de fin de semana) se ignora en silencio y se
        conserva la calibracion previa: no es una señal de que el offset haya
        cambiado, es evidencia de que esta muestra no sirve para medirlo.
        """
        now = self._clock()
        raw_delta = raw_tick_epoch - now.timestamp()
        min_s = self.config.MT5_BROKER_UTC_OFFSET_MIN_SECONDS
        max_s = self.config.MT5_BROKER_UTC_OFFSET_MAX_SECONDS
        if not (min_s <= raw_delta <= max_s):
            if self._calibration is None:
                raise BrokerClockError(
                    "No hay un tick reciente y plausible para calibrar el desfase horario "
                    "del broker, y MT5_BROKER_UTC_OFFSET_SECONDS no esta configurado"
                )
            return
        measured = _round_to_bucket(raw_delta)
        configured = self.config.MT5_BROKER_UTC_OFFSET_SECONDS
        if configured is not None:
            tolerance = self.config.MT5_BROKER_UTC_OFFSET_TOLERANCE_SECONDS
            if abs(measured - configured) > tolerance:
                raise BrokerClockError(
                    f"El desfase medido en vivo ({measured}s) difiere del configurado "
                    f"MT5_BROKER_UTC_OFFSET_SECONDS={configured}s en mas de {tolerance}s; "
                    "puede deberse a un cambio de horario de verano no reflejado en la "
                    "configuracion o a un broker con huso horario distinto al esperado"
                )
            offset = configured
        else:
            offset = measured
        if self._calibration is None or self._calibration.offset_seconds != offset:
            logger.info(
                "broker_time | offset del servidor MT5 calibrado en %ds (%.2fh) respecto a UTC",
                offset, offset / 3600,
            )
        self._calibration = _Calibration(offset, now)

    def to_utc(self, raw_epoch: float) -> datetime:
        """Convierte un epoch crudo de MT5 (tick o vela) a UTC verdadero.

        Rechaza (en vez de aceptar silenciosamente) un resultado que quede en
        el futuro mas alla de la tolerancia configurada: un offset mal
        calibrado o un timestamp corrupto del broker suele manifestarse
        exactamente asi.
        """
        if self._calibration is None:
            raise BrokerClockError("El desfase horario del broker aun no esta calibrado")
        converted = datetime.fromtimestamp(raw_epoch - self._calibration.offset_seconds, tz=UTC)
        now = self._clock()
        tolerance = timedelta(seconds=self.config.MT5_MAX_FUTURE_SKEW_SECONDS)
        if converted > now + tolerance:
            raise BrokerClockError(
                f"Timestamp normalizado {converted.isoformat()} queda en el futuro respecto "
                f"a now={now.isoformat()} mas alla de la tolerancia ({tolerance}); se descarta "
                "en vez de usarse para evitar operar con un dato no confiable"
            )
        return converted
