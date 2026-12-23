# Despliegue en Linux + Wine — Fase 8: apagado ordenado

Esta carpeta prepara una ruta de despliegue **alternativa** a
`deploy/windows/` (Fase 7, sin modificar): un VPS **Ubuntu 24.04** que
ejecuta el mismo `main.py` (Python 3.12 para Windows, sin cambios en la
estrategia) bajo **Wine 11**, administrado por **systemd**. Ningún archivo
de esta carpeta fue instalado, habilitado ni ejecutado contra un VPS real
durante esta fase (sección 12 del encargo: "NO activar automáticamente
servicios de producción"). Solo se validó localmente lo que no requiere un
VPS real — ver "Qué se verificó" más abajo.

## El problema que esta fase corrige

Antes de esta fase:

- `systemctl stop trading-signal-bot-worker` terminaba el proceso con
  `Result=success`.
- Pero `main.py` nunca registraba `STOPPING`, nunca cancelaba sus tareas de
  forma ordenada, nunca cerraba la conexión MT5 ni SQLite por su propia
  rutina de apagado — el log nunca mostraba "Recursos liberados. Apagado
  ordenado completado."

**Causa raíz**: `main.py` instala manejadores de señal (`signal.signal`)
para `SIGINT`/`SIGTERM`/`SIGBREAK`, igual que en Windows nativo. Pero
cuando `main.py` corre como un `python.exe` de Windows alojado por Wine
sobre Linux, el `SIGTERM` que `systemd` entrega es un **SIGTERM Unix real**
dirigido al PID que aloja ese proceso — y el propio runtime de Wine
consume esa señal para terminar el proceso Windows directamente, sin
traducirla jamás a un evento de control de consola de Windows
(`CTRL_BREAK_EVENT`/`CTRL_CLOSE_EVENT`) que el manejador de señales de
CPython pudiera recibir. El proceso sí termina (de ahí `Result=success`),
pero nunca pasa por la ruta de apagado ordenado de `_run()`.

**La corrección** (ver `app/core/stop_request.py` y los cambios en
`main.py`): un archivo plano de solicitud de parada, sondeado desde dentro
del propio bucle `asyncio` del worker. Un archivo es legible desde ambos
lados de la frontera de Wine sin configuración adicional: el directorio de
trabajo del proceso lo fija `systemd` (`WorkingDirectory=`) a una ruta
Linux normal, y Wine traduce de forma transparente la E/S de archivos
relativos del proceso Windows contra ese mismo CWD.

## Qué hay aquí

```
deploy/linux/
  trading-signal-bot-worker.service.template   Plantilla de unit systemd, SIN instalar
  stop-worker.sh                                ExecStop: escribe el sentinel, espera la salida real
  README.md                                      Este archivo
```

No hay un `start-worker.sh` dedicado: `ExecStart=` en la plantilla ya es
la línea completa (`wine <python.exe venv> main.py`); a diferencia de
Windows, aquí no hace falta un supervisor externo tipo `ops.supervisor`
para la detección de una segunda instancia (`Restart=on-failure` +
`KillMode=process` + el propio PID-tracking de systemd ya cubren ese caso
para un *servicio* systemd, cosa que Task Scheduler en Windows no ofrece
igual de nativamente — por eso Fase 7 sí necesitó `ops/`).

## Supuestos sobre MT5 (no validados contra un VPS real)

- El terminal MT5 corre en modo `/portable` bajo Wine, **iniciado y
  mantenido vivo de forma independiente** a este servicio (otra unidad
  systemd, un script separado, o un proceso de larga duración ya en
  ejecución). Este worker solo se **conecta** a él vía el paquete Python
  `MetaTrader5`; nunca lo inicia, detiene ni reinicia.
- `wineserver` puede ya estar corriendo (compartido por el `WINEPREFIX`)
  antes de que este servicio arranque. Si no lo está, Wine lo arranca
  automáticamente como parte de `ExecStart=`; en ese caso sería un hijo
  del proceso que esta unidad sí controla — ver la nota sobre
  `KillMode=process` más abajo para por qué eso sigue sin ponerlo en
  riesgo.
- **No validado en esta fase**: que MT5 en modo portable bajo Wine en
  Ubuntu 24.04 mantenga su sesión autenticada de forma indefinida sin una
  sesión gráfica (Xvfb/VNC) activa. Esto requiere el VPS real de Fase 8 —
  ver el checklist de validación más abajo.

## Endurecimiento preventivo de `stop-worker.sh` frente a `$MAINPID` inválido o vacío

Auditoría preventiva (ningún incidente observado en Contabo): `systemd`
puede invocar `ExecStop=` con `$MAINPID` ya vacío — por ejemplo si el
worker ya había terminado (crash, `kill` externo) entre que `systemd` lo
nota y ejecuta `ExecStop`. `stop-worker.sh` ahora distingue explícitamente
tres casos, todos registrados en el log, ninguno escribe nunca el archivo
de solicitud de parada ni envía una señal salvo que haya encontrado un PID
real, vivo y autorizado:

1. **`$MAINPID` vacío o ausente** — nada que detener; `exit 0`, sin señal,
   sin archivo.
2. **PID inválido o peligroso** — `0` (señalizaría el grupo de procesos de
   este mismo script), `1` (init/systemd), negativo (en `kill(1)`, un PID
   negativo significa "todo el grupo de procesos", no un proceso
   individual), o no numérico — se rechaza explícitamente, `exit 1`, sin
   señal, sin archivo. Cada llamada a `kill` usa además `--` antes del PID
   (`kill -TERM -- "$PID"`) como segunda capa de defensa contra esa misma
   interpretación de grupo de procesos.
3. **PID real pero ya muerto** (comportamiento preexistente, sin cambios) —
   `exit 0`, sin señal, sin archivo.

Ver `test/test_deploy_linux_scripts.py` para la cobertura de cada caso
contra procesos sustitutos desechables (nunca Wine ni MT5 reales).

## Por qué nunca se toca wineserver ni MT5.exe (sección 5)

Dos capas independientes, cualquiera de las dos basta por sí sola:

1. **`stop-worker.sh` nunca los nombra.** Su único PID de interés es el
   argumento que recibe (`$MAINPID`, el PID exacto que systemd asoció a
   esta unidad). No hay `pkill`, no hay `wineserver -k`, no hay búsqueda
   por nombre de imagen.
2. **`KillMode=process` en la unidad.** Si alguna vez systemd necesitara
   intervenir él mismo más allá de `ExecStop=` (p. ej. si `stop-worker.sh`
   excediera `TimeoutStopSec`), el modo por defecto
   (`KillMode=control-group`) enviaría esa señal a *todos* los procesos
   del cgroup de la unidad — lo que alcanzaría a `wineserver` si este
   arrancó como hijo de `ExecStart=`. `KillMode=process` confina cualquier
   señal que el propio `systemd` dispare al PID exacto registrado como
   `MAINPID`, nunca a sus hijos.

## Instalación (manual, no automatizada por esta fase)

```bash
# 1. Reemplazar los marcadores de la plantilla (sed, o a mano)
sed \
  -e 's#__REPO_ROOT__#/opt/trading-signal-bot#g' \
  -e 's#__SERVICE_USER__#tradingbot#g' \
  -e 's#__WINEPREFIX__#/home/tradingbot/.wine#g' \
  -e 's#__ENV_FILE__#/opt/trading-signal-bot/.env#g' \
  -e 's#__WINE_BINARY__#/usr/bin/wine#g' \
  -e 's#__VENV_PYTHON_WINDOWS_PATH__#C:\\\\venv\\\\Scripts\\\\python.exe#g' \
  deploy/linux/trading-signal-bot-worker.service.template \
  | sudo tee /etc/systemd/system/trading-signal-bot-worker.service

# 2. Dar permisos de ejecución al ExecStop (una sola vez)
chmod +x /opt/trading-signal-bot/deploy/linux/stop-worker.sh

# 3. Registrar la unidad (NO se ejecutó en esta fase)
sudo systemctl daemon-reload
sudo systemctl enable trading-signal-bot-worker.service
sudo systemctl start trading-signal-bot-worker.service
```

`EnvironmentFile=-__ENV_FILE__` (el `-` inicial) hace que la ausencia de
ese archivo no impida arrancar — pero sin él, `main.py` no tendrá
`TELEGRAM_BOT_TOKEN`/credenciales reales; use el mismo `.env` que ya usa
localmente, nunca uno nuevo con valores de ejemplo.

## Apagado y verificación

```bash
sudo systemctl stop trading-signal-bot-worker.service
# ExecStop (stop-worker.sh) bloquea hasta confirmar que el PID terminó
# (o hasta agotar STOP_TIMEOUT_SECONDS + su propio fallback) — systemctl
# stop no retorna antes de eso.

journalctl -u trading-signal-bot-worker.service -n 50 --no-pager
# Debe mostrarse, en este orden:
#   "Señal SIGTERM recibida..." (si Wine sí llegó a entregarla) o
#   "Solicitud de apagado detectada en .../worker.stop..."
#   "Recursos liberados. Apagado ordenado completado."

tail -n 50 /opt/trading-signal-bot/logs/trading_bot.log
```

## Rollback

Esta fase no cambia el esquema de base de datos, no modifica la estrategia
ni ningún archivo protegido por `test/test_phase7_integrity.py`. Revertir
significa simplemente dejar de usar esta unidad:

```bash
sudo systemctl stop trading-signal-bot-worker.service
sudo systemctl disable trading-signal-bot-worker.service
sudo rm /etc/systemd/system/trading-signal-bot-worker.service
sudo systemctl daemon-reload

# Volver al commit anterior a esta fase (si se desplegó desde Git):
cd /opt/trading-signal-bot
git fetch origin
git checkout <commit-anterior-a-phase8>
```

`STOP_REQUEST_FILE`/`STOP_REQUEST_POLL_SECONDS` tienen valores por defecto
seguros en `app/core/config.py` (`ops_state/worker.stop`, 2 segundos) — un
`main.py` de una versión anterior a esta fase simplemente no sondea ese
archivo ni lo conoce, así que no hay nada que limpiar en `.env` para
volver atrás. Si el `.env` real llegó a declarar `STOP_REQUEST_FILE`/
`STOP_REQUEST_POLL_SECONDS` explícitamente, son ignoradas sin error por
`extra="ignore"` en una versión de `main.py` anterior a esta fase.

## Watchdog en Linux: plantilla separada, nunca bajo Wine (PR #12)

`trading-watchdog.service.template` (nuevo en esta sub-fase) es una unidad
systemd **independiente** de la del worker, para `app.monitoring.watchdog`.
Ninguno de los dos archivos fue instalado, habilitado ni ejecutado contra
un VPS real.

### El incidente que motiva esta plantilla

Auditoría de Contabo (2026-12-22, PID 10703): `trading-watchdog.service`
permanecía `active (running)` pero llevaba más de 18 horas sin registrar
ningún heartbeat/comprobación nueva desde `2026-12-22 06:09:25`.
Evidencia observada en ese momento:

- `WCHAN=pipe_read`, un único hilo, CPU sin avance apreciable.
- `ExecStart=/usr/bin/wine .../python.exe -u -m app.monitoring.watchdog`
  — el watchdog corría **bajo Wine**.
- `Type=exec`, `Restart=on-failure`, `WatchdogUSec=0` (sin supervisión de
  systemd más allá de "¿el proceso sigue vivo?").
- `StandardInput=null`, `StandardOutput=journal`.
- `DATABASE_PATH` apuntaba a `phase8-validation/worker_smoke.db` en la
  configuración vigente en el momento de la auditoría, pero el proceso
  conservaba descriptores abiertos hacia `signals.db` y su `-wal`/`-shm`
  (`deleted`).
- El worker principal y MT5 seguían operativos con normalidad.

**Hechos confirmados por lectura de código** (no por acceso al VPS):

1. Ni `app/monitoring/watchdog.py` ni ninguno de sus imports
   (`alerts.py`, `telegram_alert_sender.py`, `models.py`,
   `app/core/logger.py`) crean o leen de un pipe, socket, `subprocess` o
   hilo/proceso adicional — no hay ningún `read()` de pipe en este código.
   `evaluate()` es puro; `read_heartbeat()` abre y cierra una conexión
   SQLite de solo lectura por ciclo con `timeout=5.0`; `AlertRepository`
   usa `busy_timeout=5000`; `send_alert()` usa `httpx.post(timeout=10.0)`
   con como máximo 2 intentos. Ninguna de estas rutas puede bloquearse de
   forma indefinida por diseño.
2. `main()` (antes de esta sub-fase) usaba `settings.DATABASE_PATH` de
   forma consistente en el único lugar donde se abre la base — no hay una
   ruta de código que mezcle dos rutas de base de datos distintas. La
   discrepancia observada entre "descriptores abiertos hacia `signals.db`"
   y "configuración vigente apuntando a `worker_smoke.db`" es, por tanto,
   más compatible con una **deriva de configuración en el tiempo** (el
   proceso 10703 llevaba horas corriendo; `EnvironmentFile=`/`Environment=`
   solo se leen al arrancar la unidad, así que un cambio posterior en el
   `.env` sin un `daemon-reload`+`restart` no afecta a un proceso ya en
   marcha) que con un bug en el código — **no verificado contra el VPS**
   (`cat /proc/10703/environ` lo confirmaría).
3. No existía ningún mecanismo de `sd_notify`/`WatchdogSec=` en todo el
   repositorio: systemd solo podía detectar que la unidad había
   *terminado*, nunca que seguía viva pero sin avanzar — exactamente la
   laguna que explica por qué permaneció "active (running)" más de 18h.

**Hipótesis mejor respaldada, no confirmada sin acceso directo al VPS**:
ejecutar un proceso que no necesita Windows/MT5 bajo Wine lo expone de
todas formas a la capa de IPC wine↔wineserver del mismo `WINEPREFIX` que
usa el worker; un bloqueo de lectura sobre ese canal (`WCHAN=pipe_read`)
es consistente con la evidencia y con el hecho de que nada en el código
Python propio del watchdog toca un pipe. `StandardInput=null` descarta que
el bloqueo viniera de un pipeline de shell externo. Esta hipótesis se
resuelve por diseño, no por depuración de Wine: el watchdog nunca necesitó
Wine, así que esta plantilla deja de usarlo por completo.

### Corrección mínima aplicada

- **`ExecStart=` usa el Python nativo de Linux** (`__VENV_PYTHON_LINUX_PATH__`),
  nunca `wine`/`python.exe`. Esto elimina de raíz la clase de bloqueo de
  IPC wine↔wineserver, sin necesidad de depurar Wine mismo.
- **`Type=notify` + `WatchdogSec=240`**: `app/monitoring/watchdog.py:main()`
  ahora llama a `_notify_systemd("READY=1")` al iniciar y a
  `_notify_systemd("WATCHDOG=1")` en cada vuelta del bucle que realmente
  termina (éxito o fallo ya capturado) — nunca si el bucle se queda
  realmente congelado, porque esa llamada no hace ninguna E/S propia. Si
  systemd deja de recibir el ping durante `WatchdogSec`, reinicia la
  unidad. El margen (4x `WATCHDOG_CHECK_INTERVAL_SECONDS`, 60s por
  defecto) absorbe reintentos normales de Telegram/SQLite sin falsos
  positivos — ver `_notify_systemd()` y el bloque `try/except` alrededor
  de `run_check_cycle()` en `main()`.
- **Un ciclo de verificación que falla ya no mata el proceso**: antes,
  cualquier excepción no capturada dentro de `run_check_cycle()` se
  propagaba fuera de `main()` sin ningún `except`, terminando el watchdog
  — el propio componente que debía avisar de fallos. Ahora se registra con
  `logger.exception` y el bucle continúa en la siguiente vuelta.
- **`StandardOutput=append:.../logs/watchdog-stdout.log`** en vez de
  `journal` (el valor por defecto de systemd): un archivo regular nunca
  puede bloquear un `read()` de pipe, eliminando esa fuente de ambigüedad
  para el futuro.
- **No se cambió `DATABASE_PATH` ni ningún valor de `.env`**: esta
  plantilla reutiliza el mismo `EnvironmentFile=` que el worker
  (`__ENV_FILE__`) en vez de asumir o fijar una ruta — la discrepancia con
  `phase8-validation/worker_smoke.db` observada en Contabo debe verificarse
  y corregirse en el `.env`/unidad real del VPS, no en esta plantilla.

### Instalación (manual, no automatizada por esta fase)

Primero, el virtualenv Linux nativo que usará `__VENV_PYTHON_LINUX_PATH__`
— **distinto** del venv Windows que usa `__VENV_PYTHON_WINDOWS_PATH__` bajo
Wine para el worker. Usa `deploy/linux/requirements-watchdog.txt` (cierre
del bloqueador #1 de la auditoría de PR #12), **nunca**
`requeriments.txt`/`requeriments-lock.txt` del worker: esos arrancan con
`MetaTrader5`, que no publica wheels para Linux, y harían fallar la
instalación en el primer paquete.

```bash
python3 -m venv /opt/trading-signal-bot/.venv-linux
/opt/trading-signal-bot/.venv-linux/bin/pip install --no-cache-dir \
  -r /opt/trading-signal-bot/deploy/linux/requirements-watchdog.txt
# Debe completarse sin intentar instalar metatrader5/numpy/pandas —
# si aparecen en la salida de pip, se está usando el archivo equivocado.
/opt/trading-signal-bot/.venv-linux/bin/python -c "import app.monitoring.watchdog" \
  # (ejecutado con WorkingDirectory=/opt/trading-signal-bot) debe
  # importar sin errores y sin tocar MetaTrader5/pandas/numpy.
```

Luego la unidad:

```bash
sed \
  -e 's#__REPO_ROOT__#/opt/trading-signal-bot#g' \
  -e 's#__SERVICE_USER__#tradingbot#g' \
  -e 's#__ENV_FILE__#/opt/trading-signal-bot/.env#g' \
  -e 's#__VENV_PYTHON_LINUX_PATH__#/opt/trading-signal-bot/.venv-linux/bin/python#g' \
  deploy/linux/trading-watchdog.service.template \
  | sudo tee /etc/systemd/system/trading-watchdog.service

# Validar la sintaxis de la unidad ANTES de habilitarla (requiere systemd
# real; no ejecutable desde un checkout sin Linux):
systemd-analyze verify /etc/systemd/system/trading-watchdog.service

sudo systemctl daemon-reload
# Verifique WATCHDOG_HEARTBEAT_FILE antes de arrancar (ver "Aislamiento
# SQLite del watchdog" más abajo — DATABASE_PATH ya no es relevante aquí):
sudo systemctl show -p Environment,EnvironmentFiles trading-watchdog 2>/dev/null || true
sudo systemctl enable trading-watchdog.service
sudo systemctl start trading-watchdog.service
```

### Verificación tras instalar

```bash
systemctl status trading-watchdog.service
# Debe mostrar "active (running)" y, con el tiempo, el watchdog debe
# seguir avanzando — confirme con journalctl o con el log de archivo:
tail -n 20 /opt/trading-signal-bot/logs/watchdog-stdout.log
# Cada línea "watchdog | sin anomalías" o "watchdog | condiciones activas: ..."
# debe aparecer aproximadamente cada WATCHDOG_CHECK_INTERVAL_SECONDS (60s).

systemctl show -p WatchdogUSec,WatchdogTimestamp trading-watchdog.service
# WatchdogUSec debe ser 240000000 (240s), no 0.
```

### Rollback

Esta corrección no cambia el esquema de base de datos, no modifica la
estrategia ni ningún archivo protegido por `test/test_phase7_integrity.py`,
no toca Telegram ni MT5 de producción, y no ejecuta operaciones Forex.
Revertir:

```bash
sudo systemctl stop trading-watchdog.service
sudo systemctl disable trading-watchdog.service
sudo rm /etc/systemd/system/trading-watchdog.service
sudo systemctl daemon-reload

# Si la unidad previa que corría bajo Wine (ExecStart=/usr/bin/wine ...)
# seguía definida con otro nombre de unidad, no se toca aquí — solo se
# elimina la unidad nueva introducida por este PR. Para volver al commit
# anterior si se desplegó desde Git:
cd /opt/trading-signal-bot
git fetch origin
git checkout <commit-anterior-a-este-PR>
```

Dado que `app.monitoring.watchdog` nunca escribe en las tablas que usa el
worker, detener o revertir esta unidad no afecta en ningún momento al
worker, a MT5 ni a los datos de señales. Ver "Aislamiento SQLite del
watchdog" justo abajo para el estado actual (posterior a PR #12) de qué
archivos toca exactamente cada proceso.

## Aislamiento SQLite del watchdog (PR de aislamiento, posterior a PR #12)

PR #12 quitó Wine del watchdog pero **dejó sin resolver** el riesgo de
fondo que motivó esa sub-fase: `app.monitoring.watchdog` seguía abriendo
conexiones SQLite (lectura de `heartbeats`, lectura/escritura de
`alert_incidents`) contra el mismo `signals.db` que el worker, bajo Wine,
escribe en modo WAL — una combinación de VFS (Wine ↔ Linux nativo) sobre
un mismo archivo WAL que ninguna sesión de desarrollo pudo probar (ver la
auditoría de compatibilidad de PR #12). Esta sub-fase elimina ese riesgo
**por diseño**, no por haber conseguido probarlo:

- **`app.monitoring.watchdog` ya no abre NINGUNA conexión a `signals.db`.**
  Lee `WATCHDOG_HEARTBEAT_FILE` (un JSON pequeño que
  `app/monitoring/heartbeat_service.py` publica atómicamente — mismo
  patrón de "escribir a `.tmp`, luego reemplazo atómico" que
  `app/core/stop_request.py`, reportado OK contra el Contabo real) en vez
  de `SELECT ... FROM heartbeats`.
- **`alert_incidents` (deduplicación/cooldown/recordatorios) vive ahora en
  `WATCHDOG_ALERTS_DATABASE_PATH`**, una base SQLite privada tocada
  exclusivamente por el proceso watchdog — nunca compartida con el
  worker ni con Wine. La lógica de `AlertManager`/`AlertRepository`
  (cooldown, severidad, recordatorios, envío a Telegram) no cambió en
  absoluto, solo la ruta del archivo.
- **El resumen diario** (`app/monitoring/daily_summary.py`, dentro del
  worker) ya no abre una conexión a la base privada del watchdog para
  contar incidentes críticos — leería el mismo riesgo de VFS cruzado,
  invertido. En su lugar, el watchdog publica un contador pequeño en
  `WATCHDOG_DAILY_INCIDENTS_FILE` cada ciclo, y el resumen diario lo lee
  de ahí (reporta `"N/D"` si el archivo falta o es de una fecha distinta
  a la del informe — nunca un `0` fabricado).
- **La tabla `alert_incidents` de `signals.db`** (creada por
  `app/repositories/migrations.py`) se deja intacta y huérfana a
  propósito, en vez de alterar el esquema compartido — no se requiere
  para este aislamiento y tocarlo sería un cambio de esquema de
  producción innecesario.

Variables nuevas (ver `.env.example`): `WATCHDOG_HEARTBEAT_FILE`,
`WATCHDOG_ALERTS_DATABASE_PATH`, `WATCHDOG_DAILY_INCIDENTS_FILE`. Deben
resolver a la **misma** ruta para el worker y para el watchdog (mismo
`EnvironmentFile=`/`.env`) — si cada unidad usara un valor distinto, el
watchdog nunca vería un heartbeat fresco aunque el worker esté sano.

## Checklist de validación contra el VPS real de Contabo

Los puntos 1-5 fueron reportados como validados por el operador contra el
VPS real de Contabo (2026-12-17) — **esta sesión de desarrollo no tiene
acceso a ese VPS y no los ejecutó ni los presenció directamente**; quedan
marcados según lo reportado, no como algo verificado aquí. El punto 6
(recuperación automática) es el foco de esta sub-fase y permanece
explícitamente pendiente de un VPS real: nada en este repositorio
puede ejecutar `systemd` de verdad, así que esa prueba no puede declararse
completada desde una sesión de desarrollo sin Linux.

1. **Arranque normal** — reportado OK.
   - [x] `systemctl start trading-signal-bot-worker` deja la unidad en
         `active (running)` (`systemctl status`).
   - [x] `journalctl -u ...` muestra el ciclo de escaneo H1/M15 avanzando
         (sin tocar la estrategia — `test_phase7_integrity.py` ya protege
         eso por hash).
   - [x] El heartbeat se mantiene `HEALTHY`, no `STARTING` indefinido.
   - [x] **Hallazgo y corrección**: durante la validación de este punto se
         observó que el watchdog generaba una alerta falsa justo después
         de un reinicio del VPS — leía la fila `heartbeats` de la corrida
         *anterior* al reinicio (ya obsoleta por su sola antigüedad) antes
         de que el worker nuevo alcanzara a escribir la suya. Corregido en
         `app/monitoring/watchdog.py:evaluate()` (ver el README raíz,
         sección "Apagado ordenado en Linux + Wine", y
         `test/test_watchdog.py`); no es un defecto específico de Wine ni
         de esta carpeta — aplica igual bajo `deploy/windows/`.
         **Pendiente**: repetir un reinicio real contra Contabo tras esta
         corrección para confirmar que la alerta falsa ya no aparece
         (no verificado todavía contra el VPS con el fix aplicado).

2. **Apagado ordenado real** — reportado OK.
   - [x] `sudo systemctl stop trading-signal-bot-worker` retorna con
         código 0 en un tiempo razonable (bien por debajo de
         `TimeoutStopSec=90`).
   - [x] El log muestra la solicitud de apagado (señal o archivo) seguida
         de "Recursos liberados. Apagado ordenado completado."
   - [x] La fila de heartbeat en SQLite quedó en `STOPPING`.
   - [x] `PRAGMA integrity_check` sobre `data/signals.db` reporta `ok`
         inmediatamente después del apagado.

3. **Sin procesos residuales** — reportado OK.
   - [x] No queda proceso del worker tras el apagado.
   - [x] MT5 permanece activo — el apagado del worker no lo afectó.

4. **Reinicio tras una parada normal** — reportado OK.
   - [x] `sudo systemctl start trading-signal-bot-worker` inmediatamente
         después de un `stop` confirmado arranca con normalidad, sin
         rastro de un archivo de solicitud residual.

5. **Timeout y fallo de apagado (simulado)**
   - [ ] Con el worker colgado deliberadamente, confirmar que
         `stop-worker.sh` agota `STOP_TIMEOUT_SECONDS`, escala a
         `SIGTERM` y luego `SIGKILL` **solo sobre ese PID**, y que
         `wineserver`/MT5 siguen sin verse afectados. (Cubierto por
         `test/test_deploy_linux_scripts.py` contra procesos sustitutos;
         no repetido contra el worker real bajo Wine.)

6. **Recuperación automática ante fallos (foco de esta sub-fase — PENDIENTE, no validado)**
   - [ ] Matar el worker de forma inesperada (`kill -KILL` directo sobre
         el PID real, **nunca** vía `stop-worker.sh` — esto simula un
         crash, no un apagado solicitado) y confirmar que `systemd`
         reinicia la unidad tras `RestartSec=30`, no antes ni nunca.
   - [ ] Confirmar que el reinicio automático arranca limpio: sin
         `ops_state/worker.stop` residual (nada debería haberlo escrito —
         la terminación fue un crash, no una solicitud de parada) y con
         heartbeat volviendo a `STARTING`→`HEALTHY`.
   - [ ] Forzar 5 caídas seguidas dentro de una ventana de 600s y
         confirmar que `systemd` deja de reiniciar (`StartLimitBurst=5`,
         `StartLimitIntervalSec=600`) en vez de entrar en un ciclo
         infinito — `systemctl status` debe mostrar la unidad en
         `failed`, requiriendo intervención manual
         (`systemctl reset-failed` + `start`).
   - [ ] Confirmar en los logs de `systemd`/`journalctl` que, si
         `ExecStop=` llegó a ejecutarse con `$MAINPID` vacío durante
         cualquiera de estas caídas (el worker ya muerto antes de que
         `systemd` corriera `ExecStop`), `stop-worker.sh` lo registra y
         termina sin error, sin intentar ninguna señal — ver la sección
         de endurecimiento de `$MAINPID` arriba.
   - [ ] Confirmar que `wineserver`/MT5 permanecen activos durante todo
         el ciclo de caída/reinicio (igual que en el punto 3, pero bajo
         una terminación real, no un apagado solicitado).

## Qué se verificó en esta fase (sin VPS real)

- `test/test_stop_request.py`: contrato completo de
  `app/core/stop_request.StopRequest` (clear/request/is_requested,
  idempotencia, creación de directorios faltantes).
- `test/test_main_shutdown.py` (ampliado): el disparador por archivo
  atraviesa exactamente la misma ruta de apagado ordenado que `SIGINT` —
  scanner cancelado, MT5 liberado, SQLite cerrado, heartbeat final en
  `STOPPING`, un archivo residual de una corrida anterior nunca detiene un
  arranque nuevo, y un reinicio inmediato tras una parada normal funciona.
- `test/test_deploy_linux_scripts.py`: sintaxis de `stop-worker.sh`
  (`bash -n`), estructura mínima requerida del `.service.template`
  (`KillMode=process`, `ExecStop=`, `RestartSec=30`,
  `StartLimitIntervalSec=600`, `StartLimitBurst=5`, ausencia de cualquier
  `pkill`/`wineserver -k`/`taskkill`), y un ensayo funcional de
  `stop-worker.sh` contra procesos sustitutos (nunca Wine ni MT5 reales):
  el camino feliz, idempotencia sobre un archivo ya existente, el camino
  de timeout (escala SIGTERM→SIGKILL solo sobre el PID exacto, nunca más
  allá, con un decoy que sobrevive sin tocarse), `$MAINPID` vacío o
  ausente, PIDs inválidos (`0`, `1`, negativos, no numéricos) rechazados
  sin señal ni archivo, y una terminación inesperada (el proceso muere por
  una señal externa, no por el sentinel, mientras el script espera).

## Qué NO se demuestra todavía

- Que Wine 11 sobre Ubuntu 24.04 real, con MT5 en modo `/portable`, se
  comporte exactamente como se describe arriba (la traducción de SIGTERM
  por el runtime de Wine está documentada por el comportamiento observado
  y la arquitectura de Wine, no reproducida aquí con un Wine real — no hay
  entorno Linux con Wine disponible en esta sesión de desarrollo).
- Que una sesión gráfica (Xvfb/VNC) mantenga a MT5 autenticado de forma
  indefinida en ese VPS.
- Cualquier medición real de CPU/RAM/disco contra Contabo — use
  `ops/diagnostics.py` (Fase 7, sin modificar) una vez desplegado.
- **La recuperación automática ante fallos reales** (punto 6 del
  checklist): que `systemd` efectivamente reinicie la unidad tras
  `RestartSec=30` ante un crash real, que `StartLimitBurst=5`/
  `StartLimitIntervalSec=600` corten un ciclo de caídas repetidas, y que
  el endurecimiento de `stop-worker.sh` frente a `$MAINPID` vacío/inválido
  se comporte igual bajo un `systemd`/Wine reales que bajo los procesos
  sustitutos de esta suite de pruebas. **No se declara validada** — solo
  el timeout/fallo de apagado (punto 5) y el resto del checklist (puntos
  1-4) fueron reportados como probados en Contabo, no la recuperación
  automática en sí.

Como en Fase 7: nada de esto se asume como válido hasta ejecutarse contra
el VPS real, y el checklist de arriba es exactamente lo que falta por
confirmar.
