# Normalización horaria de MT5 bajo Wine/Linux (Fase 8)

## 1. Causa y alcance

### Evidencia observada en el VPS (2026-12-17)

- MT5 6414, broker `MetaQuotes-Demo`, NTP sincronizado, reloj Linux en UTC correcto.
- Los 7 pares reciben ticks nuevos con normalidad.
- Ticks, velas M15 y velas H1 llegan con un desfase constante de **+7200s (+2h)**
  respecto a UTC real.

### Causa raíz

`MetaTrader5.symbol_info_tick(...).time` y el campo `time` de
`copy_rates_from_pos`/`copy_rates_range` son enteros "segundos desde
1970-01-01", pero ese entero lo genera el reloj del **servidor de trading**
del broker, no UTC. La mayoría de brokers retail —`MetaQuotes-Demo` incluido—
usan una zona horaria propia para ese reloj (históricamente EET, UTC+2 en
invierno / UTC+3 en verano, con su propio calendario de horario de verano,
independiente del de cualquier otro país).

El código anterior a este cambio interpretaba ese entero directamente como
epoch UTC:

```python
# app/services/market_data_service.py (antes)
frame["time"] = pd.to_datetime(frame["time"], unit="s", utc=True)
tick_time = datetime.fromtimestamp(raw_time, tz=UTC)
```

Esto etiqueta "hora local del broker" como si fuera UTC sin convertir nada:
exactamente el desfase constante de +7200s observado. No es específico de
Wine/Linux — el mismo código haría lo mismo en Windows — pero solo se hizo
evidente ahora porque el entorno Windows previamente usado coincidía, por
casualidad de horario, con el huso horario del broker en ese momento del año.

### Impacto real en el sistema (no solo cosmético)

Como todo el sistema trata ese valor como si fuera UTC confiable, el bug se
propaga a varias decisiones, no solo a la hora mostrada en las notificaciones:

1. **`_session_open` (app/services/strategy_service.py)**: las ventanas de
   sesión (`SESSION_START`/`SESSION_END`) y de bloqueo de rollover
   (`ROLLOVER_BLOCK_START`/`END`) se evalúan sobre un `bar_time` adelantado
   2h — el bot pudo estar generando señales 2h fuera de la ventana prevista,
   o bloqueando horas válidas, sin que ninguna prueba lo detectara porque los
   fixtures de prueba ya usaban timestamps "correctos" por construcción.
2. **`validate_bar_freshness`/`validate_tick_freshness`
   (app/services/market_data_validation.py)**: con el broker adelantado, la
   última vela/tick "parece" estar en el futuro respecto al reloj real, lo
   que hace que la antigüedad calculada (`now - last_close`) salga negativa o
   artificialmente pequeña. El chequeo de datos obsoletos quedaba casi
   neutralizado — nunca disparaba cuando debía.
3. **`MT5_TIMEZONE`** (app/core/config.py): esta variable existe desde antes
   y pretendía cubrir este caso, pero `_session_open` solo la aplica cuando
   `bar_time` llega *naive* (`bar_time.tzinfo` es `None`); como
   `MarketDataService` siempre entrega `bar_time` ya con `tzinfo=UTC` (aunque
   mal etiquetado), esa rama nunca se ejecutaba. Es decir: `MT5_TIMEZONE` ya
   era configuración muerta antes de este cambio, no la causa — se documenta
   aquí para que quede explícito, pero no se modifica (fuera del alcance de
   esta corrección: el fix real va en el punto de ingesta, no en
   `_session_open`).

### Lo que el bug NO afecta

- `expires_at_utc`, `created_at_utc`, `activated_at_utc`, `closed_at_utc` en
  la tabla `signals` (app/repositories/signal_repository.py): se calculan
  siempre a partir del reloj del propio proceso (`datetime.now(UTC)`, NTP
  sincronizado), nunca del `time` crudo de MT5. La expiración de señales y la
  deduplicación por `signal_key`/tabla no dependen del offset del broker.
- El backtester (`backtesting/backtesting.py`): no se modifica su
  comportamiento (ver sección 4).

## 1.bis Incidente de seguimiento: offset "decayendo" en Contabo (2026-12-19)

### Evidencia observada

Observación de 24h en el VPS tras el despliegue de la sección 1: MT5 y el
worker permanecieron activos, el watchdog registró 1440 comprobaciones sin
anomalías (`NRestarts=0`), nunca se vio `BrokerClockError` en los logs — pero
el offset calibrado, que había arrancado correctamente en +7200s, fue
bajando exactamente 900s cada 15 minutos: 6300, 5400, 4500, 3600, 2700,
1800, 900, 0, -900 y valores inferiores, coincidiendo con un período de
mercado Forex cerrado (fin de semana/festivo).

### Causa raíz

`BrokerClock.observe_tick` (sección 2 original) solo comprobaba que el
`raw_delta = raw_tick_epoch - now` resultante cayera dentro del rango de
offsets UTC plausibles (`MT5_BROKER_UTC_OFFSET_MIN/MAX_SECONDS`). Eso basta
para rechazar una muestra *obviamente* vieja (días de diferencia), pero no
para distinguir un tick **recién** llegado de uno **congelado**: con el
mercado cerrado, `symbol_info_tick` sigue devolviendo el mismo último tick
en cada llamada, mientras el reloj del proceso (NTP, correcto) sigue
avanzando. Cada vez que `needs_recalibration()` disparaba una nueva medición
(cada `MT5_TIME_OFFSET_RECALIBRATE_SECONDS`, 900s por defecto), ese mismo
tick congelado producía un `raw_delta` 900s menor que la vez anterior —
y, como seguía siendo "plausible" (dentro del rango UTC real), se aceptaba
como si el offset realmente hubiera cambiado. La proximidad al rango
plausible nunca fue, por sí sola, prueba de que la muestra fuera reciente —
exactamente la advertencia del requisito 1 de esta tarea.

### Corrección

`observe_tick` ahora exige, antes de cualquier otra comprobación, que el
`raw_tick_epoch` recibido haya **avanzado** respecto al último tick
plausible visto *para ese mismo símbolo* (estrictamente mayor). Una muestra
que no avanzó se trata como "tick obsoleto": se ignora en silencio y se
conserva la calibración vigente sin tocarla (ni su offset ni su
`measured_at`), en vez de remedirla. El rastreo es por símbolo (no global)
porque una sola instancia de `BrokerClock` se reutiliza entre todos los
pares de `MarketDataService` (ticks, M15 y H1), y sus ticks no llegan en
orden cronológico entre sí — comparar el raw de un símbolo contra el de
otro produciría falsos positivos de "congelado" con el mercado abierto.

`observe_tick(raw_tick_epoch, *, symbol: str = "")` gana así un parámetro
`symbol` (ambos puntos de invocación en `MarketDataService` —
`_ensure_time_calibrated` y `get_symbol_snapshot` — lo pasan como
`broker_symbol`); el valor por defecto `""` mantiene compatible cualquier
uso existente de un solo símbolo.

### Observabilidad añadida

- `broker_time | offset del servidor MT5 calibrado en ...` (ya existía):
  cubre tanto la calibración inicial como una recalibración legítima
  (cambio real de offset, p. ej. DST) — en ambos casos el offset
  efectivamente cambió.
- `broker_time | tick obsoleto para <symbol> (no avanzo ...); se conserva la
  calibracion vigente en ...` (nuevo): se emite una sola vez por símbolo al
  entrar en estado "congelado" (no en cada llamada repetida mientras dure el
  cierre de mercado, para no inundar el log) y se vuelve a habilitar en
  cuanto ese símbolo recibe un tick que sí avanza.
- `broker_time | recalibracion rechazada para <symbol>: ...` (nuevo,
  `logger.warning`): se emite justo antes de lanzar `BrokerClockError` por
  desfase entre el offset configurado y el medido en vivo — visible aunque
  el llamador no registre el texto de la excepción.

### Qué NO cambia con este seguimiento

- El rango de plausibilidad (`MT5_BROKER_UTC_OFFSET_MIN/MAX_SECONDS`), la
  tolerancia contra un offset configurado y el redondeo al cuarto de hora
  siguen exactamente igual — la corrección añade una comprobación *antes*
  de esas, no las reemplaza.
- `backtesting/backtesting.py` sigue sin normalizar (`normalize_broker_time
  =False`), sin cambios (ver sección 3).
- Ninguna migración, estrategia, indicador, scoring, regla de riesgo,
  Telegram/outbox ni infraestructura de Contabo se tocó.

### Pruebas de regresión (`test/test_broker_time.py`)

- Reproduce la secuencia exacta observada (96 pasos de 15 min con el mismo
  tick congelado) y confirma que el offset ya no decae.
- Fin de semana completo congelado seguido de una reapertura con un tick
  fresco que refleja un cambio real de DST: confirma que la congelación no
  bloquea una recalibración legítima posterior.
- Dos símbolos compartiendo un mismo `BrokerClock`, uno congelado y otro con
  ticks frescos normales: confirma que el congelado no corrompe ni bloquea
  al otro.
- Un tick corrupto/futuro que sí avanza pero cae fuera del rango plausible:
  sigue descartándose igual que antes (sin relación con el bug de
  congelación).

## 2. Diseño de la corrección

`app/services/broker_time.py` (`BrokerClock`) es el único punto del proyecto
que convierte un epoch crudo de MT5 a UTC verdadero.
`app/services/market_data_service.py` lo invoca **una sola vez** por cada
valor crudo, inmediatamente al leerlo de MT5 (`get_closed_bars`,
`get_historical_bars`, `get_symbol_snapshot`); todo el resto del sistema
(estrategia, tracker, persistencia, scanner) solo recibe `datetime` ya
normalizados y jamás vuelve a aplicarles un offset — por construcción no hay
un segundo punto donde la conversión pueda repetirse.

### Cómo se determina el offset

1. **Medición automática (comportamiento por defecto)**: se compara el campo
   `time` de un tick en vivo contra el reloj del propio proceso
   (`datetime.now(UTC)`, confirmado NTP-sincronizado), y se redondea al
   cuarto de hora más cercano (`_BUCKET_SECONDS = 900`) — la granularidad
   mínima de cualquier huso horario real — para absorber la latencia normal
   de red/publicación sin confundirla con un cambio real de offset.
2. **Muestras implausibles se ignoran, no se aplican**: si el tick usado
   para medir está demasiado desfasado para ser un offset UTC real (p. ej.
   una cotización congelada de un fin de semana, con ~48h de diferencia
   aparente), se descarta esa muestra y se conserva la calibración vigente —
   nunca se interpreta como "el offset cambió a 48 horas".
3. **Recalibración periódica** (`MT5_TIME_OFFSET_RECALIBRATE_SECONDS`,
   15 min por defecto) + oportunista en cada tick disponible: esto es lo que
   hace que un cambio de horario de verano se absorba solo, sin desplegar
   código ni tocar configuración — la siguiente calibración después de la
   transición simplemente mide el nuevo valor.
4. **Override manual opcional** (`MT5_BROKER_UTC_OFFSET_SECONDS`): si se
   fija, se usa como autoritativo (útil si el broker no entrega un tick
   fresco al arrancar), pero **sigue contrastándose** contra cada medición en
   vivo disponible; si difieren más de
   `MT5_BROKER_UTC_OFFSET_TOLERANCE_SECONDS`, se trata como desfase
   desconocido (`BrokerClockError`) en vez de aplicarse ciegamente — así un
   valor fijado antes de un cambio de DST y nunca actualizado se detecta en
   vez de mal-fechar cada vela silenciosamente.
5. **Nunca se asume `+7200s` ni ningún otro valor fijo sin verificación**: el
   valor por defecto es "desconocido hasta medirse"; si no hay forma de
   calibrar (sin tick plausible y sin override) se falla de forma segura
   (`BrokerClockError`), nunca se asume offset 0 ni ningún otro valor.

### Guardas de seguridad

- **Timestamps futuros se rechazan**: todo valor normalizado se compara
  contra "ahora + `MT5_MAX_FUTURE_SKEW_SECONDS`" (60s por defecto); si lo
  excede, se descarta en vez de usarse — captura tanto un offset mal
  calibrado como un dato corrupto del broker.
- **Fallo seguro ante desfase desconocido**: `BrokerClockError` nunca se
  traga en silencio; `app/workers/scanner.py` la trata igual que
  `StaleMarketDataError`/`InvalidMarketDataError` — la señal de ese par se
  descarta en ese ciclo (contabilizada en `runtime_state.signal_rejected()`),
  nunca se genera ni evalúa con un reloj no confiable.
- **Sin doble normalización**: la conversión ocurre exactamente una vez, en
  el punto de ingesta; todo lo demás opera sobre `datetime` ya en UTC
  verdadero. `test/test_broker_time.py` incluye una prueba explícita de que
  convertir el mismo valor crudo repetidas veces nunca acumula el offset.
- **Consistencia entre ticks y velas**: una sola instancia de `BrokerClock`
  vive dentro de cada `MarketDataService` y se reutiliza para ticks, M15 y H1
  dentro del mismo ciclo, así que todos comparten el mismo offset calibrado.

## 3. Limitación documentada para datos históricos (backtesting)

El offset medido es el **actual** del servidor de trading en el momento de la
medición. Para una vela recién cerrada esto es válido por definición. Para un
rango histórico arbitrario (el caso de `backtesting/backtesting.py`,
que descarga meses o años de velas vía `copy_rates_range`), **no** se puede
asumir que el offset de hoy aplique a todo el rango: si el broker usa horario
de verano, una vela de enero (invierno) y una de julio (verano) pueden tener
offsets reales distintos entre sí, y ninguno de los dos es necesariamente el
medido hoy.

Por eso `MarketDataService` acepta `normalize_broker_time: bool` (por
defecto `True`) y `backtesting/backtesting.py` lo construye explícitamente
con `normalize_broker_time=False`: el backtester conserva exactamente el
mismo comportamiento de siempre (timestamps de MT5 sin convertir). Corregir
retroactivamente el histórico del backtester queda **fuera de alcance** de
este cambio — exigiría reconstruir, por broker y por rango de fechas, el
calendario de DST efectivamente vigente en cada tramo, y volver a validar
walk-forward los resultados contra esa nueva interpretación, algo que debe
decidirse y ejecutarse como su propio trabajo, no como efecto colateral de
esta corrección.

**Consecuencia práctica**: los resultados de backtesting no cambian con este
cambio (ver sección de pruebas), pero siguen heredando la misma limitación
de interpretación horaria que tenían antes — un backtest sobre sesiones
horarias específicas (`SESSION_START`/`END`, `ROLLOVER_BLOCK_*`) puede estar
igual de desalineado con la hora real del broker en el pasado de lo que
estaba el bot en vivo antes de esta corrección. No se "rompe" nada nuevo; se
documenta una limitación preexistente que esta corrección no pretende
resolver.

## 4. Qué no cambia

- Estrategia H1/M15, indicadores (EMA/RSI/MACD/ATR/ADX), score y filtros:
  ninguna regla de entrada/salida/riesgo se tocó.
- Persistencia SQLite y migraciones existentes: no se creó ninguna migración
  ni se reescribió ningún dato ya almacenado.
- Seguimiento virtual, watchdog/heartbeat, reconexión automática de MT5,
  apagado ordenado bajo Wine: sin cambios funcionales.
- Backtesting: mismo comportamiento (`normalize_broker_time=False`, ver
  sección 3).

## 5. Riesgo transitorio conocido en el despliegue

`StrategyService._active_setup` compara el `bar_time` de la vela actual
contra `PendingSetup.detected_bar_time`, persistido en la tabla
`pending_setups` (app/repositories/setup_repository.py). Un setup `PENDING`
creado **antes** de este despliegue tiene su `detected_bar_time` escrito con
el offset viejo (+2h adelantado); tras desplegar, las velas nuevas llegan ya
corregidas (atrasadas ~2h respecto a esa fecha vieja), por lo que ese setup
en particular no podrá confirmarse ni expirar por conteo de velas hasta que
el reloj real alcance esa marca vieja (como mucho, una ventana del tamaño
del offset, p. ej. ~2h). No hay pérdida ni corrupción de datos — es un
retraso transitorio y autolimitado, acotado al mismo orden de magnitud que
`SETUP_EXPIRATION_BARS`. No se escribió ninguna migración para "arreglar"
estas filas porque son estado transitorio de la estrategia, no historial de
señales — y las restricciones de esta tarea prohíben tocar datos de
producción existentes.

## 6. Procedimiento de despliegue

1. Fusionar `feature/phase8-mt5-time-normalization` a `main` solo después de
   que CI (Windows) esté en verde.
2. En el VPS: `git pull`, sin reiniciar MT5 ni el watchdog como parte de este
   cambio (eso lo hace el propio despliegue habitual del equipo).
3. No es necesario fijar `MT5_BROKER_UTC_OFFSET_SECONDS` en `.env` — el
   comportamiento por defecto (autodetección) ya resuelve el caso reportado
   (MetaQuotes-Demo, +7200s). Fijarlo manualmente solo tiene sentido si se
   observa que el terminal no entrega un tick utilizable al arrancar.
4. Reiniciar `trading-bot.service` (y, si estaba inactivo, `trading-watchdog.service`)
   según el procedimiento habitual del equipo — no está incluido en el
   alcance de esta entrega iniciar servicios en el VPS.
5. Verificar en los logs la línea `broker_time | offset del servidor MT5
   calibrado en ...` y confirmar que el valor reportado coincide con el
   offset real conocido del broker (p. ej. 7200s para MetaQuotes-Demo en
   horario de invierno EET).
6. Confirmar que las señales nuevas llevan un `bar_time`/hora de señal
   consistente con la hora de mercado real (ya no adelantada 2h).

## 7. Procedimiento de rollback

Si algo no calibra como se espera (p. ej. `BrokerClockError` persistente en
los logs y ninguna señal nueva se genera):

1. Revertir el despliegue al commit anterior a esta corrección
   (`git checkout <commit-anterior>` + reinicio del servicio), que restaura
   el comportamiento previo (sin normalización, con el desfase conocido).
2. Alternativamente, sin revertir código: fijar
   `MT5_BROKER_UTC_OFFSET_SECONDS` explícitamente en `.env` al valor medido
   manualmente (p. ej. `date -u` en el VPS vs. hora reportada por MT5) y
   reiniciar el worker — esto evita depender de que haya un tick disponible
   al arrancar, sin desactivar la corrección por completo.
3. Ninguna migración de base de datos se aplicó, por lo que el rollback no
   requiere ningún paso adicional sobre `data/signals.db`.

## 8. Riesgos pendientes

- La ventana de ~15 minutos de `MT5_TIME_OFFSET_RECALIBRATE_SECONDS` significa
  que, exactamente en el momento de una transición de DST, puede haber hasta
  ese margen de tiempo con el offset previo todavía vigente antes de la
  recalibración automática. Dado que `SCAN_INTERVAL_SECONDS` es de 60s y cada
  vela M15 nueva dispara una recalibración oportunista vía
  `get_symbol_snapshot`, en la práctica el margen real observado debería ser
  menor; no se ha podido verificar esto contra una transición de DST real del
  broker en producción (fuera del alcance: no se reinicia ni se opera el VPS
  como parte de esta entrega).
- La limitación de backtesting (sección 3) sigue abierta como trabajo futuro
  si se decide corregir retroactivamente el histórico.
- **Arranque en frío con mercado ya cerrado y sin `MT5_BROKER_UTC_OFFSET_
  SECONDS` configurado** (ver sección 1.bis): el primer tick que el proceso
  ve nunca tiene un "anterior" con el que compararse, así que, si ese primer
  tick ya está congelado pero cae dentro del rango plausible, igual
  bootstrapea la calibración a partir de él (comportamiento documentado
  desde la sección 2, sin cambios). Para ese escenario (reinicio del worker
  con el mercado cerrado) sigue recomendándose fijar
  `MT5_BROKER_UTC_OFFSET_SECONDS` explícitamente en vez de depender de la
  autodetección.

## Seguimiento: el rango pedido a `copy_rates_range` (2026-12-23)

`get_historical_bars` convertía a UTC las velas recibidas, pero enviaba a MT5
los límites `start`/`end` en UTC sin desplazarlos al reloj del bróker. Con un
offset de +7200s, el tracker recibía velas 2 horas (o más) anteriores a las
pedidas y podía cerrar una señal virtual con precios previos a su entrada.
Ahora los límites se desplazan con el mismo offset antes de la consulta. Con
`normalize_broker_time=False` (backtesting) no cambia nada.
