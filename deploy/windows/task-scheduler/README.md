# Task Scheduler — plantillas sin registrar (Fase 7)

Estos dos archivos `.xml.template` **no están registrados en ningún
Task Scheduler** y esta fase no ejecuta `schtasks` ni `Register-ScheduledTask`
contra ninguna máquina. Son plantillas para que un operador humano las
revise, complete los marcadores `__PLACEHOLDER__` y decida registrarlas
manualmente en el VPS real durante la Fase 8.

## La distinción que importa: `worker` vs `watchdog`

MetaTrader5 es una aplicación de escritorio. El worker (`main.py`) importa
el paquete `MetaTrader5`, que habla con el terminal MT5 — una app gráfica
que necesita una **sesión interactiva** con escritorio real.

| Opción de Task Scheduler | Qué sesión usa | ¿Vale para el worker (MT5)? | ¿Vale para el watchdog? |
|---|---|---|---|
| **Run only when user is logged on** | La sesión interactiva real del usuario (RDP conectado o consola local) | **Sí — es la única opción validable sin un VPS real** | Sí, pero innecesariamente restrictivo |
| **Run whether user is logged on or not** | Session 0 / una sesión de servicio sin escritorio interactivo | **NO — no hay garantía de que MT5 pueda abrir su interfaz o adjuntarse correctamente ahí; no validado, no asumir que funciona** | **Sí — el watchdog nunca importa MetaTrader5, solo lee la fila `heartbeats` de SQLite** |

Por eso hay dos plantillas distintas, no una genérica:

- `worker-task.xml.template` — `LogonType=InteractiveToken`,
  `RunOnlyIfLoggedOn` (equivalente XML de "Run only when user is logged
  on"). Dispara en el logon de una cuenta **estándar, no administrativa**
  (sección 10) dedicada al bot, y ejecuta `start-worker.ps1`.
- `watchdog-task.xml.template` — `RunLevel=LeastPrivilege` sin requerir
  sesión interactiva (equivalente de "Run whether user is logged on or
  not"), porque no necesita acceso al escritorio.

## S4U y las alertas de Telegram del watchdog

`watchdog-task.xml.template` usa `LogonType=S4U` (sin contraseña
almacenada — sección 10: "no guardar contraseñas Windows en scripts").
Microsoft documenta que un token S4U **no tiene credenciales de red**: no
puede autenticarse con NTLM/Kerberos contra otro recurso de Windows (un
recurso compartido `\\servidor\recurso`, un servicio con delegación
Kerberos) ni descifrar archivos EFS (que necesitan la clave privada
derivada de la contraseña original de inicio de sesión).

Esa limitación documentada es sobre **autenticación de Windows a un
recurso de red**, no sobre conectividad TCP/IP saliente en general. El
envío de alertas del watchdog (`app/monitoring/telegram_alert_sender.py`,
Fase 5, sin modificar) hace exactamente esto:

```python
httpx.post(f"https://api.telegram.org/bot{token}/sendMessage", ...)
```

Una petición HTTPS saliente a un servidor público, autenticada a nivel de
aplicación con el token del bot embebido en la URL — nunca con el
usuario/contraseña de Windows, nunca contra un recurso que requiera
NTLM/Kerberos/EFS. Por el modelo de tokens documentado por Microsoft, esto
**no debería verse afectado** por la ausencia de credenciales de red de
S4U: abrir un socket TLS hacia Internet no es "acceso a un recurso de
red" en el sentido que esa limitación describe.

**Dicho esto, esto sigue sin estar demostrado contra un Windows Server
real** (sección 2 del encargo: "no dar por válida la configuración S4U
sin comprobar ese requisito"). Lo que ningún análisis de este repositorio
puede confirmar sin ese VPS:

- Si el VPS exige un proxy saliente autenticado (sí requeriría
  credenciales de red, y entonces S4U fallaría para esto).
- Si alguna política de firewall/Windows Defender distingue el tipo de
  sesión del proceso saliente (infrecuente, pero no verificado aquí).

**Propuesta (mínimos privilegios, sin contraseña almacenada, compatible
con las alertas):** mantener `S4U` como configuración por defecto de
`watchdog-task.xml.template` — es la opción de menor privilegio y la que
no requiere una sesión interactiva permanente — pero **antes de confiar
en ella en producción**, la Fase 8 debe ejecutar una prueba explícita:
registrar la tarea, forzar un `Start-ScheduledTask`, y confirmar en
`logs\watchdog.log` que una alerta de prueba llegó a Telegram, todo con
ninguna sesión de usuario conectada. Si esa prueba falla, la alternativa
segura inmediata es cambiar `RunOnlyIfLoggedOn` a `true` en la plantilla
del watchdog (igual que el worker) — pierde la ventaja de "sin sesión
interactiva" pero sigue sin necesitar una cuenta administrativa ni una
contraseña almacenada. Hasta completar esa prueba, la conectividad de red
del watchdog bajo S4U queda **NOT_VERIFIED**, no asumida.

## Qué NO se demuestra todavía

Ninguna prueba local de esta fase puede confirmar que:

- El terminal MT5 arranca solo tras un reinicio completo de Windows sin
  que un humano inicie sesión primero.
- La sesión RDP puede desconectarse (no cerrar sesión — ver más abajo)
  sin que MT5 pierda su contexto gráfico.
- Que una tarea S4U del watchdog realmente alcance `api.telegram.org`
  sin ninguna sesión interactiva conectada (ver la sección anterior:
  técnicamente se espera que sí, pero no probado contra un VPS real).

Eso requiere un VPS Windows real (Fase 8) y queda marcado explícitamente
como **NO VALIDADO** en el informe de esta fase — no se afirma que el bot
pueda operar 24/7 sin supervisión humana hasta comprobarlo ahí.

Nota práctica para la Fase 8: en Windows, **desconectar** una sesión RDP
(botón "x" del cliente, o `tscon`) deja la sesión activa en el servidor —
MT5 sigue corriendo. **Cerrar sesión** (logoff) sí la termina. La tarea
"At log on" + "Run only when user is logged on" depende de que el
operador nunca cierre sesión, solo desconecte — otro punto a validar, no
a asumir, contra el VPS real.

## No reemplaza nada existente

Ninguna plantilla reinicia MT5 por sí sola ni reemplaza la reconexión de
Fase 3: el `Action` de cada tarea es únicamente `start-worker.ps1` /
`start-watchdog.ps1`, que a su vez delegan en `ops.supervisor`
(reinicio con backoff y límite de reintentos) — Task Scheduler solo
arranca el supervisor una vez por sesión/arranque; el supervisor es quien
decide si reiniciar el proceso hijo tras una caída.
