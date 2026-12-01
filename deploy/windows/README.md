# Despliegue en Windows Server — Fase 7

Herramientas de **preparación** para un futuro VPS Windows. Nada aquí se
ejecutó contra un VPS real, ningún servicio de Windows fue instalado,
ninguna tarea de Task Scheduler fue registrada, y la máquina del
propietario no fue modificada más allá de lo que esta propia carpeta y
`ops/` añaden al repositorio. Ver el informe final de Fase 7 para el
detalle de qué se verificó y qué queda pendiente de un VPS real.

## Qué hay aquí

```
deploy/windows/
  common.ps1              Funciones compartidas (dot-sourced por todos los demás)
  preflight.ps1            Verificación de entorno, solo lectura
  install.ps1               Instalación idempotente (venv + pip install -r lock + smoke test)
  configure.ps1              Crea .env desde .env.example sin sobrescribir uno existente
  start-worker.ps1             Inicia el worker bajo ops.supervisor
  start-watchdog.ps1             Inicia el watchdog (Fase 5, sin modificar) bajo ops.supervisor
  stop-worker.ps1                  Apagado ordenado de 'worker' o 'watchdog' (-Target)
  status.ps1                        Estado del supervisor + ops.diagnostics
  backup-sqlite.ps1                  Backup verificado (envuelve ops.sqlite_backup)
  restore-sqlite.ps1                   Restaura a un archivo NUEVO (nunca in situ)
  update.ps1                            Actualización controlada a un ref exacto
  rollback.ps1                           Revierte al ref anterior (o uno explícito)
  task-scheduler/                        Plantillas .xml sin registrar + README
```

No hay `deploy/windows/tests/`: las pruebas de estos scripts viven junto a
las demás en `test/` (`test_deploy_scripts_syntax.py`,
`test_deploy_scripts_functional.py`) para que un solo `pytest` siga
siendo la única forma de ejecutar toda la suite del proyecto — sección 3:
"no crear scripts innecesarios si pueden consolidarse de forma sencilla".

Toda la lógica no trivial (backup/restore vía la Online Backup API,
supervisor de procesos con backoff, diagnóstico) vive en el paquete
Python `ops/` (`../../ops/`), con su propia cobertura de pytest. Los
scripts de PowerShell son envoltorios finos sobre `ops/` y sobre
`app/monitoring/watchdog.py` (Fase 5, **sin modificar**) — nunca
reimplementan esa lógica en PowerShell.

## Requisitos del VPS (estimaciones a evaluar, no medidas reales — sección 2)

| Recurso | Valor inicial a evaluar | Nota |
|---|---|---|
| CPU | 4 vCPU | El worker es single-process/asyncio; MT5 añade su propio uso nativo |
| RAM | 8 GB | Terminal MT5 + Python + SO; sin medición real todavía |
| Disco | 80–100 GB SSD | Incluye SO, Python, backups, logs, histórico de investigación si se copia |
| SO | Windows Server compatible con el terminal MT5 de escritorio | A confirmar contra la versión exacta del broker |
| Python | 3.12 x64 | Única versión verificada contra el paquete `MetaTrader5` (ver `.github/workflows/ci.yml`) |
| Acceso remoto | RDP restringido (ver sección Seguridad) | Nunca RDP abierto a cualquier IP |

Presupuesto de espacio a vigilar en la Fase 8 (con `status.ps1`/`ops.diagnostics`, nunca inventado aquí):
terminal MT5, entorno Python (`.venv`), `data\signals.db` + sus `-wal`/`-shm`,
`logs\*.log` (rotados, ver `app/core/logger.py`), `backups\*.db` (retención
configurable, ver `backup-sqlite.ps1 -Keep`), y los CSV de `research/` si
se copian al VPS (voluminosos — no se moverán sin necesidad concreta).

## Modelo de sesión de Windows — el punto crítico

MetaTrader5 es una aplicación de escritorio; el worker la usa a través del
paquete Python `MetaTrader5`, que habla con una instancia de terminal ya
autenticada. Ver `task-scheduler/README.md` para la tabla completa, pero
en resumen:

- **El worker necesita una sesión interactiva** ("Run only when user is
  logged on"). "Run whether user is logged on or not" (Session 0) **no
  está validado** para MT5 — no se asume que funcione.
- **El watchdog no la necesita**: solo lee SQLite, nunca importa
  `MetaTrader5`. Puede correr en Session 0 (plantilla `S4U`) sin esa
  restricción. S4U no da credenciales de red de Windows (NTLM/Kerberos/
  EFS), pero las alertas de Telegram del watchdog son una petición HTTPS
  saliente con el token del bot en la URL, no una autenticación de
  Windows — se espera que funcione igual bajo S4U, aunque la
  conectividad real contra `api.telegram.org` sin sesión interactiva
  sigue sin probarse contra un VPS (ver `task-scheduler/README.md`,
  sección "S4U y las alertas de Telegram del watchdog", para el análisis
  completo y la prueba que la Fase 8 debe ejecutar antes de confiar en ello).
- Ningún inicio de sesión automático se configuró ni se recomienda como
  solución por defecto (sección 5); el operador decide cómo mantener la
  sesión interactiva activa en el VPS real (RDP desconectado, no cerrado).

**No validado todavía, marcado explícitamente como tal**: que el terminal
MT5 y el worker arranquen solos tras un reinicio completo de Windows sin
intervención humana, y que una sesión RDP desconectada (no cerrada)
preserve el contexto gráfico de MT5 indefinidamente. Ambos requieren un
VPS Windows real (Fase 8).

## Supervisor vs. watchdog

- **Watchdog** (`app/monitoring/watchdog.py`, Fase 5, sin modificar):
  detecta fallas leyendo el heartbeat en SQLite. Nunca inicia, detiene ni
  reinicia ningún proceso.
- **Supervisor** (`ops/supervisor.py`, nuevo en esta fase): inicia el
  proceso que se le indique (`worker` o `watchdog`), evita una segunda
  instancia (`ops/process_lock.py`), y decide si reiniciarlo tras una
  caída — con backoff exponencial y un límite de reintentos por ventana
  de tiempo (nunca un ciclo infinito). No reinicia nada por una caída
  *temporal* de MT5 que la reconexión de Fase 3 ya absorbe: solo actúa
  cuando el proceso del sistema operativo que él mismo lanzó termina.

Estados (`ops/supervisor.SupervisorState`, mismo vocabulario que
`app.monitoring.models.WorkerStatus` de Fase 5): `STARTING`, `HEALTHY`,
`DEGRADED` (reintentando tras una salida con error), `STOPPING`,
`STOPPED` (apagado ordenado confirmado), `UNHEALTHY` (límite de
reintentos agotado; requiere intervención).

## Instalación local (lo único que esta fase ejecuta de verdad)

```powershell
cd deploy\windows
.\preflight.ps1                 # solo lectura
.\install.ps1                   # venv + pip install -r requeriments-lock.txt + smoke test
.\configure.ps1                 # crea .env desde .env.example (si no existe)
# Editar .env a mano con credenciales reales — ningún script las pide ni las escribe.
.\status.ps1                    # heartbeat/SQLite/disco/backups, sin requerir MT5 ni Telegram reales
```

`start-worker.ps1`/`start-watchdog.ps1` quedan preparados pero **no se
ejecutaron contra una cuenta ni un Telegram reales durante esta fase** —
ver el informe final para qué se probó con procesos sustitutos inertes
en `test/test_deploy_scripts_functional.py`.

## Respaldos y restauración

`backup-sqlite.ps1` usa la Online Backup API de SQLite
(`sqlite3.Connection.backup()`, en `ops/sqlite_backup.py`) — nunca copia
el archivo `.db` a pelo, que es inseguro en modo WAL con escrituras en
curso. Cada backup se verifica (`PRAGMA integrity_check`/`quick_check`)
antes de aceptarse con su nombre final; uno corrupto nunca sobrescribe el
anterior. Retención configurable (`-Keep`, por defecto 14).

`restore-sqlite.ps1` **nunca escribe sobre la base en uso**: siempre
restaura a un archivo nuevo bajo `-DestinationDir` y imprime los pasos
manuales exactos para, si se decide usarlo, detener los procesos,
revisarlo y conmutarlo a mano. Ningún backup ni restauración se probó
contra una base de producción real en esta fase — las pruebas usan SQLite
temporal (`test/test_ops_sqlite_backup.py`).

Recomendación para la Fase 8 (no contratada ahora): copiar los backups
fuera del VPS (otro disco, otra región) — esta fase no contrata
almacenamiento externo.

## Actualizaciones y rollback

`update.ps1 -Ref <tag-o-commit>` nunca ejecuta `git pull`: siempre
`fetch` + `checkout` al commit resuelto exacto, y se niega a correr sobre
un árbol de trabajo sucio. Secuencia: backup -> detener lo que esté
corriendo -> checkout controlado -> reinstalar desde el lock -> validar
-> reiniciar solo lo que estaba corriendo -> registrar
`ops_state\last_update.json` para que `rollback.ps1` (sin `-Ref`) sepa
a qué volver. `rollback.ps1` repite la secuencia en reversa y, antes de
reiniciar nada, compara el `schema_version` de la base contra el
`SCHEMA_VERSION` del código al que se vuelve — si la base quedó en una
versión más nueva que ese código, se detiene y recomienda restaurar el
backup anterior en vez de arrancar contra un esquema que el código viejo
no sabe leer.

## Diagnóstico operativo

```powershell
.\status.ps1 [-Deep]
```

Combina el estado del supervisor (PID, reinicios, `OS process` real) con
`ops.diagnostics` (heartbeat, estado MT5 tal como lo reportó el worker,
integridad SQLite, espacio en disco, antigüedad del último backup) —
todo verificable sin una cuenta de bróker real. Vocabulario fijo: `OK`,
`WARNING`, `ERROR`, `NOT_VERIFIED` — nunca se declara `OK` algo que no se
pudo comprobar.

## Seguridad — checklist (a aplicar manualmente en el VPS real, Fase 8)

- [ ] Cuenta Windows **estándar dedicada** para el bot (nunca Administrador
      para operar normalmente — sección 10).
- [ ] RDP restringido por IP/VPN, nunca abierto a cualquier origen.
- [ ] Firewall de salida: solo lo que el bot necesita (servidor del
      bróker MT5, `api.telegram.org`, el origen de actualizaciones de
      Windows/Python) — el worker nunca publica un puerto entrante; no
      necesita una API HTTP para avisar a Telegram.
- [ ] Permisos NTFS: `.env`, `data\`, `backups\`, `logs\` legibles solo
      por la cuenta del bot y administradores, no por "Users" en general.
- [ ] `.env` nunca en Git (ya aplicado: `.gitignore`), nunca en un XML de
      tarea, nunca en un argumento de línea de comandos, nunca en un log
      (`app/core/logger.py` ya redacta tokens — Fase 1/5, sin modificar).
- [ ] Actualizaciones de seguridad de Windows activas.

## Limitaciones conocidas de esta fase

- Todo lo relativo a reinicio completo de Windows, sesión RDP
  desconectada de larga duración, y comportamiento de MT5 en Session 0
  queda **NO VALIDADO** — requiere el VPS real de la Fase 8.
- `start-worker.ps1`/`start-watchdog.ps1` se probaron con procesos
  sustitutos inertes (`python -c "..."`), nunca con el worker real
  conectado a MT5 ni con Telegram real.
- Esta fase no afirma que el sistema pueda operar 24/7 sin supervisión
  humana, ni que la estrategia sea rentable (ver el informe de Fase 6:
  evidencia estadística mixta o insuficiente, defecto de costes
  preexistente documentado en `research/README.md`).

## Checklist para la Fase 8 (no iniciada en esta fase)

- [ ] Contratar el VPS y medir CPU/RAM/disco reales con `status.ps1`
      durante al menos una semana antes de fijar el tamaño final.
- [ ] Registrar las tareas de `task-scheduler/` (completando los
      marcadores) y validar arranque tras un reinicio real.
- [ ] Validar sesión RDP desconectada vs. cerrada contra MT5 real.
- [ ] Ejecutar `update.ps1`/`rollback.ps1` una vez cada uno contra una
      copia real antes de confiar en ellos en producción.
- [ ] Mantener la cuenta demo + seguimiento virtual (SignalTracker) hasta
      que la Fase 6 (o una futura revalidación) deje de reportar
      "evidencia mixta o insuficiente" antes de considerar dinero real.
