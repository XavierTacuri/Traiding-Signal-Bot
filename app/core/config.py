from __future__ import annotations

import logging
import os
from datetime import time
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

from dotenv import dotenv_values
from pydantic import (
    BeforeValidator,
    Field,
    NonNegativeFloat,
    PositiveFloat,
    PositiveInt,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

FOREX_PAIRS = ("EURUSD", "GBPUSD", "USDJPY", "USDCHF", "AUDUSD", "USDCAD", "NZDUSD")

# Known renamed/removed settings from before the config audit (Fase 2). Keys are the
# obsolete names once seen in .env; values point to the field that replaced them.
# pydantic-settings' extra="ignore" drops unknown keys silently, so without this check
# an obsolete TIMEFRAME/PAIRS line looks like effective configuration but has zero
# effect. Intentionally a short, explicit list (not generic typo detection) to avoid
# false positives on unrelated OS/CI environment variables.
_OBSOLETE_ENV_VARS = {
    "TIMEFRAME": "LOWER_TIMEFRAME / HIGHER_TIMEFRAME",
    "PAIRS": "FOREX_PAIRS",
}

def _split_pairs(value: object) -> object:
    if isinstance(value, str):
        return [item.strip().upper() for item in value.split(",") if item.strip()]
    return value

# NoDecode tells pydantic-settings to skip its own JSON-decode attempt for this
# env var (it otherwise treats list[str] as a "complex" type and tries json.loads()
# on the raw string before any validator runs, which fails for a plain comma-separated
# value like "EURUSD,GBPUSD"). This left FOREX_PAIRS unusable from a real .env file.
PairList = Annotated[list[str], NoDecode, BeforeValidator(_split_pairs)]

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=True)
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_CHAT_ID: str = ""
    TELEGRAM_DEBUG_HOLD: bool = False
    TELEGRAM_MAX_RETRIES: PositiveInt = 3
    LOWER_TIMEFRAME: str = "M15"
    HIGHER_TIMEFRAME: str = "H1"
    SCAN_INTERVAL_SECONDS: PositiveInt = 60
    PAIR_DELAY_SECONDS: float = Field(default=0, ge=0)
    FOREX_PAIRS: PairList = Field(default_factory=lambda: list(FOREX_PAIRS))
    LOWER_TIMEFRAME_BARS: PositiveInt = 300
    HIGHER_TIMEFRAME_BARS: PositiveInt = 300
    TREND_EMA_FAST: PositiveInt = 50
    TREND_EMA_SLOW: PositiveInt = 200
    ENTRY_EMA_FAST: PositiveInt = 20
    ENTRY_EMA_SLOW: PositiveInt = 50
    RSI_PERIOD: PositiveInt = 14
    ATR_PERIOD: PositiveInt = 14
    ADX_PERIOD: PositiveInt = 14
    MIN_ADX: float = 20
    MAX_ADX: float = 45
    RSI_BUY_TRIGGER: float = Field(default=52, ge=0, le=100)
    RSI_SELL_TRIGGER: float = Field(default=48, ge=0, le=100)
    PULLBACK_DISTANCE_ATR_MULT: NonNegativeFloat = 0.20
    MIN_BODY_ATR_MULT: NonNegativeFloat = 0.25
    MAX_PRICE_EMA_DISTANCE_ATR_MULT: NonNegativeFloat = 1.20
    MIN_VOLATILITY_RATIO: NonNegativeFloat = 0.0001
    STOP_BUFFER_ATR_MULT: NonNegativeFloat = 0.25
    SWING_LOOKBACK_BARS: PositiveInt = 7
    MIN_STOP_ATR_MULT: NonNegativeFloat = 0.50
    MAX_STOP_ATR_MULT: NonNegativeFloat = 2.50
    RISK_REWARD_RATIO: PositiveFloat = 2.0
    SETUP_EXPIRATION_BARS: PositiveInt = 4
    MIN_SIGNAL_SCORE: int = Field(default=75, ge=0, le=100)
    MAX_SPREAD_ATR_RATIO: NonNegativeFloat = 0.10
    MAX_CORRELATED_SIGNALS: PositiveInt = 1
    BACKTEST_DEFAULT_SPREAD_POINTS: PositiveFloat = 20.0
    MT5_TIMEZONE: str = "UTC"
    SYSTEM_TIMEZONE: str = "UTC"
    TRADING_TIMEZONE: str = "UTC"
    SESSION_START: time = time(6, 0)
    SESSION_END: time = time(18, 0)
    ROLLOVER_BLOCK_START: time = time(21, 55)
    ROLLOVER_BLOCK_END: time = time(22, 15)

    # ==============================
    # MT5 — reconexión y timeouts (Fase 3)
    # ==============================
    # Backoff exponencial con jitter: 5s -> 10s -> 20s -> 40s -> 60s (tope), nunca
    # instantáneo ni sin límite superior, para no martillar el terminal/broker
    # durante una caída prolongada ni bloquear el event loop con reintentos.
    MT5_RECONNECT_INITIAL_DELAY_SECONDS: PositiveFloat = 5.0
    MT5_RECONNECT_MAX_DELAY_SECONDS: PositiveFloat = 60.0
    MT5_RECONNECT_BACKOFF_MULTIPLIER: float = Field(default=2.0, gt=1.0)
    # Límite de espera para initialize()/terminal_info() de conexión y para una
    # consulta individual (symbol_info, copy_rates_*, symbol_info_tick). No cancela
    # la llamada nativa bloqueada (ver app/services/mt5_connection.py); solo acota
    # cuánto tiempo se espera antes de declarar la operación degradada.
    MT5_CONNECT_TIMEOUT_SECONDS: PositiveFloat = 15.0
    MT5_REQUEST_TIMEOUT_SECONDS: PositiveFloat = 10.0
    # Antigüedad máxima aceptada del último tick (bid/ask) antes de rechazar una
    # señal por datos obsoletos.
    MT5_MAX_TICK_AGE_SECONDS: PositiveInt = 120
    # Una vela cerrada se considera obsoleta si su cierre teórico quedó más atrás
    # que (duración del timeframe * este múltiplo). >1 para tolerar latencia normal
    # de publicación del broker sin confundirla con desconexión.
    MT5_STALE_BAR_AGE_MULTIPLIER: float = Field(default=3.0, ge=1.0)

    # ==============================
    # Normalización horaria del broker MT5 (Fase 8)
    # ==============================
    # MT5 reporta ticks/velas como epoch, pero generado por el reloj del
    # servidor de trading del broker (no necesariamente UTC). Ver
    # app/services/broker_time.py y docs/mt5-time-normalization.md para el
    # informe completo del incidente (desfase +7200s observado en producción).
    #
    # None (por defecto): el offset se mide automáticamente comparando un
    # tick en vivo contra el reloj del propio proceso; se reajusta solo tras
    # un cambio de horario de verano, sin tocar esta configuración.
    # Si se fija un valor, se usa como autoritativo pero igual se contrasta
    # contra cada medición en vivo disponible (ver MT5_BROKER_UTC_OFFSET_
    # TOLERANCE_SECONDS): un valor desactualizado tras un cambio de DST se
    # detecta en vez de aplicarse ciegamente.
    MT5_BROKER_UTC_OFFSET_SECONDS: int | None = None
    # Rango de offsets UTC plausibles (cualquier huso horario real del mundo),
    # usado para descartar una muestra de calibración implausible (p. ej. una
    # cotización congelada de fin de semana) sin tratarla como el nuevo offset.
    MT5_BROKER_UTC_OFFSET_MIN_SECONDS: int = -12 * 3600
    MT5_BROKER_UTC_OFFSET_MAX_SECONDS: int = 14 * 3600
    # Diferencia máxima tolerada entre el offset configurado y el medido en
    # vivo antes de tratarlo como desconocido (bloqueo seguro). Debe ser menor
    # que una hora (cambio típico de DST) para detectar ese caso, pero mayor
    # que el bucket de redondeo de 900s para no disparar por ruido normal.
    MT5_BROKER_UTC_OFFSET_TOLERANCE_SECONDS: PositiveInt = 1800
    # Cada cuánto se vuelve a medir el offset a partir de un tick en vivo
    # (además de cada vez que haya uno disponible de forma oportunista). Corto
    # frente a una transición de horario de verano para que el bot se
    # autoajuste en minutos, no en el siguiente despliegue.
    MT5_TIME_OFFSET_RECALIBRATE_SECONDS: PositiveInt = 900
    # Un timestamp ya normalizado que aún así quede en el futuro respecto a
    # "ahora" más allá de esta tolerancia se trata como inválido: un offset
    # mal calibrado o un dato corrupto del broker suele manifestarse así.
    MT5_MAX_FUTURE_SKEW_SECONDS: PositiveInt = 60

    # ==============================
    # Persistencia y seguimiento virtual (Fase 4)
    # ==============================
    # Ruta del archivo SQLite local. Relativa al directorio de trabajo del
    # proceso; nunca se versiona en Git (ver .gitignore).
    DATABASE_PATH: str = "data/signals.db"
    # Apaga únicamente el seguimiento virtual (activación + evaluación de
    # TP/SL); el registro persistente de señales y la deduplicación siguen
    # activos siempre, pues reemplazan el estado en memoria de la Fase 3.
    SIGNAL_TRACKING_ENABLED: bool = True
    # Nº de velas M15 que una señal puede esperar una cotización viva antes de
    # expirar sin haberse activado virtualmente (p. ej. por una desconexión
    # prolongada de MT5). Mismo orden de magnitud que SETUP_EXPIRATION_BARS,
    # pero deliberadamente independiente: expira la señal ya confirmada, no
    # el setup de la estrategia.
    SIGNAL_EXPIRATION_BARS: PositiveInt = 4
    # Intervalo mínimo entre pasadas del tracker; se evalúa dentro del mismo
    # ciclo de escaneo (no se crea un segundo loop) y simplemente se omite la
    # pasada si no ha transcurrido este tiempo desde la anterior.
    TRACKER_INTERVAL_SECONDS: PositiveInt = 60
    # Si es False, solo se notifica la señal nueva (comportamiento de Fase 3);
    # los eventos de resultado (activación/TP/SL/expiración/ambiguo) no se
    # encolan en el outbox.
    SIGNAL_RESULT_NOTIFICATIONS_ENABLED: bool = True

    # ==============================
    # Observabilidad, heartbeat y watchdog (Fase 5)
    # ==============================
    # Apaga heartbeat/watchdog/alertas/resumen diario. El logging base
    # (consola + archivo) no depende de esta bandera.
    MONITORING_ENABLED: bool = True
    LOG_LEVEL: str = "INFO"
    # ~LOG_MAX_BYTES * (LOG_BACKUP_COUNT + 1) en disco como máximo (5 MB x 6 = 30 MB por defecto).
    LOG_MAX_BYTES: PositiveInt = 5_000_000
    LOG_BACKUP_COUNT: PositiveInt = 5
    # Cada cuánto el worker escribe su heartbeat (fila única, no un historial
    # que crezca sin límite).
    HEARTBEAT_INTERVAL_SECONDS: PositiveInt = 30
    # El watchdog considera el heartbeat obsoleto más allá de este umbral.
    HEARTBEAT_STALE_AFTER_SECONDS: PositiveInt = 180
    WATCHDOG_CHECK_INTERVAL_SECONDS: PositiveInt = 60
    # Tiempo tras arrancar el watchdog durante el cual no se genera alerta
    # por heartbeat ausente u obsoleto (el worker puede seguir inicializando
    # MT5). Fase 8: también cubre una fila de heartbeat preexistente (de la
    # corrida anterior a un reinicio del VPS) cuyo timestamp antecede a este
    # arranque del watchdog — sin esto, cada reinicio normal generaba una
    # alerta falsa por la antigüedad de esa fila, antes de que el worker
    # nuevo alcanzara a escribir la suya propia (ver app/monitoring/
    # watchdog.py:evaluate()). No aplica a un heartbeat escrito después de
    # este arranque: una caída real mientras el VPS ya está en marcha sigue
    # alertando de inmediato.
    WATCHDOG_STARTUP_GRACE_SECONDS: PositiveInt = 300
    # Tiempo tras observar status=STOPPING durante el cual un heartbeat
    # obsoleto se interpreta como apagado ordenado, no como caída.
    WATCHDOG_SHUTDOWN_GRACE_SECONDS: PositiveInt = 60
    ALERT_COOLDOWN_SECONDS: PositiveInt = 900
    # Tope de recordatorios repetidos para un mismo incidente crítico
    # prolongado; evita reintentos indefinidos de la misma alerta.
    ALERT_MAX_REMINDERS: PositiveInt = 3
    DAILY_SUMMARY_ENABLED: bool = False
    DAILY_SUMMARY_TIME: time = time(7, 0)
    DAILY_SUMMARY_TIMEZONE: str = "UTC"

    # ==============================
    # Apagado ordenado bajo Wine/systemd (Fase 8)
    # ==============================
    # Ruta (relativa al directorio de trabajo del proceso, igual que
    # DATABASE_PATH) de un archivo de solicitud de parada. Necesario porque,
    # bajo Wine, una señal Unix (SIGTERM) enviada al PID que aloja el
    # proceso python.exe de Windows es consumida por el propio runtime de
    # Wine antes de llegar al manejador de señales de CPython (ver
    # app/core/stop_request.py): systemctl stop termina el proceso con
    # Result=success, pero sin pasar por _run()'s ordered-shutdown path.
    # Un archivo plano, en cambio, se puede sondear desde dentro del propio
    # proceso sin depender de esa traducción de señales.
    STOP_REQUEST_FILE: str = "ops_state/worker.stop"
    # Cada cuánto main.py sondea STOP_REQUEST_FILE. Debe ser corto frente al
    # timeout de ExecStop en el unit de systemd (deploy/linux/*.service.template)
    # para que la detección del archivo nunca sea el cuello de botella del
    # apagado ordenado.
    STOP_REQUEST_POLL_SECONDS: PositiveFloat = 2.0

    # ==============================
    # Aislamiento SQLite del watchdog (Fase 8, PR de aislamiento)
    # ==============================
    # El watchdog (Linux nativo) ya no abre ninguna conexión SQLite contra
    # DATABASE_PATH (signals.db), que el worker escribe bajo Wine — esa
    # combinación de VFS (Wine <-> Linux nativo) sobre un mismo archivo WAL
    # quedó sin poder probarse (auditoría de PR #12) y es el riesgo que
    # este aislamiento elimina por diseño. app/monitoring/heartbeat_service.py
    # publica aquí, atómicamente (app/core/atomic_file.py), el mismo
    # contenido que hoy también escribe en la fila ``heartbeats`` de
    # signals.db (esa escritura SQLite no desaparece: sigue sirviendo a
    # ops/diagnostics.py y al resumen diario dentro del propio worker).
    WATCHDOG_HEARTBEAT_FILE: str = "ops_state/watchdog_heartbeat.json"
    # Base SQLite privada del watchdog para ``alert_incidents`` (deduplicación,
    # cooldown, recordatorios) — tocada exclusivamente por el proceso
    # watchdog, nunca compartida con el worker ni con Wine.
    WATCHDOG_ALERTS_DATABASE_PATH: str = "ops_state/watchdog_alerts.db"
    # El watchdog publica aquí, cada ciclo, cuántos incidentes CRITICAL
    # siguen abiertos hoy — app/monitoring/daily_summary.py (dentro del
    # worker) lee este archivo en vez de abrir una conexión a
    # WATCHDOG_ALERTS_DATABASE_PATH, que sería el mismo riesgo de VFS
    # cruzado invertido.
    WATCHDOG_DAILY_INCIDENTS_FILE: str = "ops_state/watchdog_daily_incidents.json"

    @field_validator("FOREX_PAIRS")
    @classmethod
    def validate_forex_pairs(cls, pairs: list[str]) -> list[str]:
        if not pairs:
            raise ValueError("FOREX_PAIRS no puede estar vacío")
        invalid = sorted(set(pairs) - set(FOREX_PAIRS))
        if invalid:
            raise ValueError(f"Pares no autorizados: {', '.join(invalid)}")
        duplicates = sorted({pair for pair in pairs if pairs.count(pair) > 1})
        if duplicates:
            raise ValueError(f"Pares duplicados en FOREX_PAIRS: {', '.join(duplicates)}")
        return pairs

    @field_validator("MT5_TIMEZONE", "SYSTEM_TIMEZONE", "TRADING_TIMEZONE", "DAILY_SUMMARY_TIMEZONE")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (KeyError, ValueError) as exc:
            raise ValueError(f"Zona horaria IANA inválida: {value}") from exc
        return value

    @field_validator("LOG_LEVEL")
    @classmethod
    def validate_log_level(cls, value: str) -> str:
        name = value.upper()
        if name not in logging.getLevelNamesMapping():
            raise ValueError(f"LOG_LEVEL inválido: {value}")
        return name

    @model_validator(mode="after")
    def validate_strategy_shape(self) -> Settings:
        if self.LOWER_TIMEFRAME.upper() != "M15" or self.HIGHER_TIMEFRAME.upper() != "H1":
            raise ValueError("La estrategia requiere LOWER_TIMEFRAME=M15 y HIGHER_TIMEFRAME=H1")
        if self.TREND_EMA_FAST >= self.TREND_EMA_SLOW:
            raise ValueError("TREND_EMA_FAST debe ser menor que TREND_EMA_SLOW")
        if self.ENTRY_EMA_FAST >= self.ENTRY_EMA_SLOW:
            raise ValueError("ENTRY_EMA_FAST debe ser menor que ENTRY_EMA_SLOW")
        if self.MIN_ADX > self.MAX_ADX:
            raise ValueError("MIN_ADX no puede ser mayor que MAX_ADX")
        if self.MIN_STOP_ATR_MULT > self.MAX_STOP_ATR_MULT:
            raise ValueError("MIN_STOP_ATR_MULT no puede ser mayor que MAX_STOP_ATR_MULT")
        if self.RSI_BUY_TRIGGER <= self.RSI_SELL_TRIGGER:
            raise ValueError("RSI_BUY_TRIGGER debe ser mayor que RSI_SELL_TRIGGER")
        if bool(self.TELEGRAM_BOT_TOKEN) != bool(self.TELEGRAM_CHAT_ID):
            raise ValueError(
                "TELEGRAM_BOT_TOKEN y TELEGRAM_CHAT_ID deben configurarse ambos o ninguno"
            )
        if self.MT5_RECONNECT_MAX_DELAY_SECONDS < self.MT5_RECONNECT_INITIAL_DELAY_SECONDS:
            raise ValueError(
                "MT5_RECONNECT_MAX_DELAY_SECONDS no puede ser menor que "
                "MT5_RECONNECT_INITIAL_DELAY_SECONDS"
            )
        return self

    @model_validator(mode="after")
    def validate_monitoring_shape(self) -> Settings:
        """Catches threshold combinations that would either do nothing or
        generate false alerts during normal operation (brief section 15),
        rather than letting an arbitrary-looking number pass silently."""
        if self.HEARTBEAT_STALE_AFTER_SECONDS <= self.HEARTBEAT_INTERVAL_SECONDS:
            raise ValueError(
                "HEARTBEAT_STALE_AFTER_SECONDS debe ser mayor que HEARTBEAT_INTERVAL_SECONDS "
                "(de lo contrario cada heartbeat normal parecería obsoleto)"
            )
        if self.WATCHDOG_CHECK_INTERVAL_SECONDS > self.HEARTBEAT_STALE_AFTER_SECONDS:
            raise ValueError(
                "WATCHDOG_CHECK_INTERVAL_SECONDS no puede ser mayor que "
                "HEARTBEAT_STALE_AFTER_SECONDS (el watchdog debe revisar al menos una vez "
                "dentro de cada ventana de obsolescencia)"
            )
        if self.WATCHDOG_STARTUP_GRACE_SECONDS < self.HEARTBEAT_STALE_AFTER_SECONDS:
            raise ValueError(
                "WATCHDOG_STARTUP_GRACE_SECONDS debe ser al menos HEARTBEAT_STALE_AFTER_SECONDS"
            )
        if self.ALERT_COOLDOWN_SECONDS < self.WATCHDOG_CHECK_INTERVAL_SECONDS:
            raise ValueError(
                "ALERT_COOLDOWN_SECONDS no puede ser menor que WATCHDOG_CHECK_INTERVAL_SECONDS "
                "(de lo contrario cada revisión reenviaría la misma alerta)"
            )
        return self

    @model_validator(mode="after")
    def validate_broker_time_shape(self) -> Settings:
        """Ver app/services/broker_time.py: el offset del reloj del broker
        nunca se fija a ciegas, pero su configuración sí debe ser internamente
        consistente para que la calibración automática/verificación en vivo
        tengan sentido (brief Fase 8, sección de diseño)."""
        if self.MT5_BROKER_UTC_OFFSET_MIN_SECONDS >= self.MT5_BROKER_UTC_OFFSET_MAX_SECONDS:
            raise ValueError(
                "MT5_BROKER_UTC_OFFSET_MIN_SECONDS debe ser menor que "
                "MT5_BROKER_UTC_OFFSET_MAX_SECONDS"
            )
        if self.MT5_BROKER_UTC_OFFSET_SECONDS is not None and not (
            self.MT5_BROKER_UTC_OFFSET_MIN_SECONDS
            <= self.MT5_BROKER_UTC_OFFSET_SECONDS
            <= self.MT5_BROKER_UTC_OFFSET_MAX_SECONDS
        ):
            raise ValueError(
                "MT5_BROKER_UTC_OFFSET_SECONDS debe estar entre "
                "MT5_BROKER_UTC_OFFSET_MIN_SECONDS y MT5_BROKER_UTC_OFFSET_MAX_SECONDS"
            )
        return self

def _detect_obsolete_env_vars(env_file: str | None) -> list[str]:
    """Look for renamed/removed setting names in both the OS environment and the
    .env file content (pydantic-settings reads both, but only the latter is not
    reflected in os.environ). Returns the sorted obsolete names actually present."""
    sources: dict[str, str | None] = dict(os.environ)
    if env_file and Path(env_file).is_file():
        sources |= dotenv_values(env_file)
    return sorted(name for name in _OBSOLETE_ENV_VARS if name in sources)

def warn_obsolete_env_vars(env_file: str | None = ".env") -> None:
    """Fail fast with an actionable message instead of letting extra='ignore'
    silently discard TIMEFRAME/PAIRS and create a false impression of effective
    configuration. Never includes the variables' values, only their names."""
    found = _detect_obsolete_env_vars(env_file)
    if found:
        hints = "; ".join(f"{name} -> use {_OBSOLETE_ENV_VARS[name]}" for name in found)
        raise RuntimeError(
            "Variables de entorno obsoletas detectadas (sin efecto real: "
            f"pydantic-settings las descarta silenciosamente): {hints}. "
            "Elimínelas o renómbrelas en su .env antes de continuar."
        )

settings = Settings()
warn_obsolete_env_vars()
