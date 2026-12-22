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

Incidente de seguimiento (produccion, Contabo, 2026-12): con el mercado
cerrado (fin de semana), MT5 sigue devolviendo el ULTIMO tick conocido
(congelado) en cada llamada. Ese tick congelado, comparado contra un reloj
de proceso que sigue avanzando, produce un ``raw_delta`` que se reduce en
~900s cada vez que ``needs_recalibration()`` dispara una nueva medicion —
y, como ese delta seguia cayendo dentro del rango de offsets plausibles,
``observe_tick`` lo aceptaba como si el offset realmente hubiera cambiado:
7200, 6300, 5400, ... hasta offsets negativos, sin que ``BrokerClockError``
se disparara nunca. La proximidad al rango plausible NO prueba que la
muestra sea reciente. La correccion exige que un tick, para poder
(re)calibrar, haya avanzado respecto al ultimo tick valido visto para ese
mismo simbolo (``raw_tick_epoch`` estrictamente mayor); una muestra que no
avanzo se trata como "congelada" y se conserva la calibracion vigente sin
tocarla, en vez de remedirla.

Auditoria de seguimiento (produccion, Contabo, 2026-12): con el mercado
abierto, los siete pares recibiendo ticks frescos y la calibracion estable
en 7200s (confirmado por una auditoria independiente de MT5), el log seguia
mostrando "tick obsoleto para EURUSD" varias veces al dia. No era un
simbolo congelado: eran dos llamadas a ``symbol_info_tick`` para el mismo
simbolo (una desde ``MarketDataService._ensure_time_calibrated``, otra
desde ``get_symbol_snapshot``) a milisegundos de distancia dentro de la
misma evaluacion, muy por debajo del segundo de resolucion del campo
``time`` de MT5 — la segunda llegaba con el mismo entero que la primera y
``observe_tick`` la clasificaba (correctamente) como "no avanzo", pero con
el mismo mensaje que usaria un simbolo realmente congelado. Ver
``_SAME_CYCLE_GRACE_SECONDS``: una muestra que no avanzo pero llega dentro
de esa ventana desde la ultima calibracion exitosa se registra en DEBUG en
vez de INFO, sin tocar la calibracion ni el resto de la logica.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from app.core.logger import logger

if TYPE_CHECKING:
    from app.core.config import Settings

_BUCKET_SECONDS = 900  # 15 minutos: granularidad minima de cualquier offset UTC real

# Ventana para distinguir "dos llamadas a symbol_info_tick del mismo ciclo"
# de "simbolo genuinamente congelado" (ver docstring del modulo, auditoria
# Contabo 2026-12): una muestra que no avanzo pero llega dentro de este
# margen desde la ultima calibracion exitosa se registra en DEBUG, no INFO.
_SAME_CYCLE_GRACE_SECONDS = 2.0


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
        # Ultimo raw epoch *plausible* visto por simbolo (no por llamada): una
        # instancia de BrokerClock es compartida por varios simbolos dentro de
        # un mismo MarketDataService, y sus ticks no avanzan en el mismo orden
        # entre si — por eso el rastro de frescura es por simbolo, nunca global.
        self._last_plausible_raw: dict[str, float] = {}
        self._frozen_logged: set[str] = set()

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

    def observe_tick(self, raw_tick_epoch: float, *, symbol: str = "") -> None:
        """Alimenta un tick en vivo para (re)calibrar o verificar el offset.

        ``symbol`` identifica de que instrumento viene el tick: un mismo
        ``BrokerClock`` se reutiliza para todos los pares de
        ``MarketDataService``, y sus ticks no llegan en orden cronologico
        entre si (uno puede cotizar cada segundo y otro cada varios), asi que
        la frescura se evalua por simbolo, nunca comparando el raw de un
        simbolo contra el de otro.

        Primero se descarta una muestra que no avanzo (``raw_tick_epoch`` no
        es estrictamente mayor que la ultima muestra plausible vista para
        este simbolo): un tick congelado — mercado cerrado — se sigue
        reportando igual en cada llamada mientras el reloj del proceso sigue
        avanzando, y usar solo la plausibilidad del offset resultante para
        decidir si remedir (el bug observado en produccion: el offset
        "medido" a partir de un tick congelado se reduce ~900s en cada
        recalibracion periodica porque nada distinguia esa muestra de una
        fresca). Esa muestra se ignora en silencio y se conserva la
        calibracion vigente.

        Una muestra que si avanzo pero cae fuera del rango de offsets UTC
        reales (``MT5_BROKER_UTC_OFFSET_MIN/MAX_SECONDS``) tambien se ignora
        sin tratarla como el nuevo offset — eso cubre un timestamp corrupto o
        del futuro.
        """
        now = self._clock()
        previous_raw = self._last_plausible_raw.get(symbol)
        if previous_raw is not None and raw_tick_epoch <= previous_raw:
            # Llegar aqui exige una muestra plausible previa para este simbolo
            # (unica forma de poblar _last_plausible_raw), lo que a su vez ya
            # garantiza una calibracion vigente: nunca es None en este punto.
            assert self._calibration is not None
            since_calibration = (now - self._calibration.measured_at).total_seconds()
            if since_calibration <= _SAME_CYCLE_GRACE_SECONDS:
                # Llego pegada a la ultima calibracion exitosa: muy probable
                # que sea la segunda de dos llamadas a symbol_info_tick dentro
                # de la misma evaluacion (ver _SAME_CYCLE_GRACE_SECONDS), no un
                # simbolo congelado. No se marca _frozen_logged: si de verdad
                # deja de avanzar, la proxima muestra (ya fuera de esta
                # ventana) se registra con el aviso normal mas abajo.
                logger.debug(
                    "broker_time | tick repetido para %s dentro del mismo ciclo "
                    "(%.3fs desde la ultima calibracion); se ignora sin marcarlo como congelado",
                    symbol or "<default>", since_calibration,
                )
                return
            if symbol not in self._frozen_logged:
                logger.info(
                    "broker_time | tick obsoleto para %s (no avanzo desde la ultima muestra "
                    "valida); se conserva la calibracion vigente en %ds",
                    symbol or "<default>", self._calibration.offset_seconds,
                )
                self._frozen_logged.add(symbol)
            return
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
        # La muestra avanzo y su offset aparente es plausible: a partir de
        # aqui se confia en ella como referencia de frescura futura, se haya
        # terminado usando para recalibrar o no (ver el rechazo por tolerancia
        # mas abajo).
        self._last_plausible_raw[symbol] = raw_tick_epoch
        self._frozen_logged.discard(symbol)
        measured = _round_to_bucket(raw_delta)
        configured = self.config.MT5_BROKER_UTC_OFFSET_SECONDS
        if configured is not None:
            tolerance = self.config.MT5_BROKER_UTC_OFFSET_TOLERANCE_SECONDS
            if abs(measured - configured) > tolerance:
                logger.warning(
                    "broker_time | recalibracion rechazada para %s: medicion en vivo (%ds) "
                    "difiere del configurado MT5_BROKER_UTC_OFFSET_SECONDS=%ds en mas de %ds",
                    symbol or "<default>", measured, configured, tolerance,
                )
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
