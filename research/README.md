# Fase 6 — Validación estadística de la estrategia

Herramientas de investigación independientes del bot en producción. Nada aquí modifica `app/`, `backtesting/`, la estrategia, el score, SQLite operativo, el heartbeat ni el watchdog. No ejecuta operaciones ni envía mensajes reales.

## Qué hay aquí

- `analysis/metrics.py` — win rate, profit factor, expectancy, drawdown en R, rachas, intervalos de confianza (Wilson, aproximación normal) y bootstrap por bloques (preserva dependencia temporal; nunca un bootstrap i.i.d. ingenuo).
- `analysis/temporal.py` — separación cronológica in-sample/out-of-sample con purga de operaciones que cruzan el límite, y ventanas walk-forward de parámetros fijos (sin reoptimización).
- `analysis/score_diagnostics.py` — reevaluación del hallazgo H-04 (piso estructural del score, correlación score↔resultado, poder discriminatorio).
- `analysis/data_quality.py` — auditoría de huecos, duplicados y OHLC inválido en un histórico, sin inventar ni interpolar nada.
- `studies/run_studies.py` — orquesta el motor real (`backtesting.backtesting.BacktestEngine`) sobre datos CSV ya descargados: reproduce el baseline original, corre el estudio extendido (IS/OOS, walk-forward, por par, incertidumbre, score, correlación) y la sensibilidad a costes. Nunca reimplementa la simulación.
- `reports/` — salidas JSON de la última ejecución (no sobrescribe `backtesting/results/`).

## Origen de los datos históricos

Los CSV usados por `run_studies.py` **no están en este repositorio** (son voluminosos: ~4 años × 7 pares en M15/H1). Se descargaron una sola vez, en modo exclusivamente de lectura, desde el terminal MT5 demo ya autenticado del usuario (`mt5.copy_rates_range`, sin credenciales nuevas, sin `order_send`). El M15 debió descargarse en bloques de ~300 días: una sola llamada que abarque más de ~1000-1200 días falla con `(-2, 'Terminal: Invalid params')` en este broker — una limitación real del terminal, no del código. Cada colección incluye un `metadata.json` con proveedor, fecha de descarga, cobertura real, duplicados y huecos encontrados.

Para reproducir: coloque `{PAR}_H1.csv` y `{PAR}_M15.csv` (columnas `time,open,high,low,close,tick_volume,spread,real_volume`) en un directorio y ejecute:

```powershell
python -m research.studies.run_studies --csv-directory <ruta> --output-directory research\reports
```

No se ejecuta en GitHub Actions (puede tardar varios minutos con varios años de M15); es un estudio manual, reproducible a demanda.

## Limitaciones conocidas

- **Los informes guardados en `reports/` son brutos.** Se generaron antes de que el motor descontara costes: sus 237 operaciones y -3,10R no incluyen spread, comisión, slippage ni swap, así que el resultado neto es previsiblemente peor. Para actualizarlos hay que volver a ejecutar `run_studies.py` con los CSV originales, que no están en el repositorio.
- **Su estudio de sensibilidad no medía costes.** El spread solo actuaba como filtro de admisión y, además, el valor de cada escenario se ignoraba en las velas con spread histórico. Por eso los tres escenarios daban casi el mismo resultado. Ahora se varía el spread que pagan las operaciones (`spread_multiplier`) sobre las mismas señales.
- Una versión anterior de este documento decía que la columna de spread histórico estaba vacía. No concuerda con los datos: las 53 operaciones de `backtesting/results/trades.csv` tienen spreads de 1 a 19 puntos, y escenarios de 20, 30 y 60 puntos con la columna vacía habrían rechazado muchas más señales.
- Comisión, slippage y swap valen 0 si no se indican (`--commission-per-lot`, `--slippage-points`, `--swap-file`). El detalle del modelo está en el README principal, sección "Costes de ejecución".
- La reproducción del baseline se ejecuta sin costes a propósito: comprueba el motor contra el resultado original, no la rentabilidad.
- 4 años de historial, no "varios años" ilimitados: elección deliberada por tiempo de cómputo, no por falta de datos disponibles (el broker ofrece H1 desde ~2016-2017).
- El seguimiento virtual (SignalTracker) de producción no tiene aún señales reales suficientes para comparar contra esta simulación — no se fabricó ninguna señal para completar esa comparación.
- Ningún resultado aquí implica rentabilidad real ni garantizada; son operaciones simuladas.
