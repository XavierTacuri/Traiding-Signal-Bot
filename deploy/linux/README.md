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

## Checklist de validación contra el VPS real de Contabo (no ejecutado en esta fase)

Nada de lo siguiente se demostró contra una máquina real; es la secuencia
exacta que Fase 8 pide validar antes de confiar en este despliegue.

1. **Arranque normal**
   - [ ] `systemctl start trading-signal-bot-worker` deja la unidad en
         `active (running)` (`systemctl status`).
   - [ ] `journalctl -u ...` muestra el ciclo de escaneo H1/M15 avanzando
         (sin tocar la estrategia — `test_phase7_integrity.py` ya protege
         eso por hash).
   - [ ] El heartbeat (`ops/diagnostics.py` o una consulta directa a
         `data/signals.db`) se mantiene `HEALTHY`, no `STARTING` indefinido.

2. **Apagado ordenado real**
   - [ ] `sudo systemctl stop trading-signal-bot-worker` retorna con
         código 0 en un tiempo razonable (bien por debajo de
         `TimeoutStopSec=90`).
   - [ ] El log muestra "Solicitud de apagado detectada en ..." (o la
         línea de señal, si Wine sí llegó a entregarla en esa máquina
         concreta) seguido de "Recursos liberados. Apagado ordenado
         completado."
   - [ ] La fila de heartbeat en SQLite quedó en `STOPPING` (no
         `HEALTHY` ni `STARTING`) — verificable con
         `python -m ops.diagnostics` o una consulta SQL directa de
         solo lectura.
   - [ ] `PRAGMA integrity_check` sobre `data/signals.db` reporta `ok`
         inmediatamente después del apagado (la Online Backup API de
         `ops/sqlite_backup.py`, sin modificar, sirve para esto sin
         copiar el archivo en caliente).

3. **Sin procesos residuales**
   - [ ] `ps aux | grep python.exe` (o `wine python.exe`) no muestra el
         proceso del worker tras el apagado.
   - [ ] `ps aux | grep -i mt5` (o el nombre del ejecutable del terminal)
         **sigue mostrando** el proceso de MT5 — el apagado del worker no
         debe haberlo afectado.
   - [ ] `ps aux | grep wineserver` — si `wineserver` seguía vivo antes
         del apagado del worker (por el `WINEPREFIX` compartido con MT5),
         **sigue vivo después** también.

4. **Reinicio tras una parada normal**
   - [ ] `sudo systemctl start trading-signal-bot-worker` inmediatamente
         después de un `stop` confirmado arranca con normalidad — sin
         detenerse de inmediato por un archivo de solicitud residual
         (`ls ops_state/worker.stop` debe no existir entre un `stop` y el
         siguiente `start`).

5. **Timeout y fallo de apagado (simulado, no esperado en operación normal)**
   - [ ] Con el worker colgado deliberadamente (p. ej. un breakpoint o un
         `kill -STOP` temporal sobre el PID, revertido después), confirmar
         que `stop-worker.sh` agota `STOP_TIMEOUT_SECONDS`, escala a
         `SIGTERM` y luego `SIGKILL` **solo sobre ese PID**, y que
         `wineserver`/MT5 siguen sin verse afectados.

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
  (`KillMode=process`, `ExecStop=`, ausencia de cualquier `pkill`/
  `wineserver -k`/`taskkill`), y un ensayo funcional de `stop-worker.sh`
  contra procesos sustitutos (nunca Wine ni MT5 reales): el camino feliz
  (el proceso sustituto sale solo al ver el sentinel) y el camino de
  timeout (un proceso que ignora el sentinel, confirmando que el script
  escala SIGTERM→SIGKILL solo sobre el PID exacto que se le dio, nunca
  más allá).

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

Como en Fase 7: nada de esto se asume como válido hasta ejecutarse contra
el VPS real, y el checklist de arriba es exactamente lo que falta por
confirmar.
