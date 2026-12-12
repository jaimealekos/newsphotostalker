# Adopción de la librería común `webstalker` (0.2.0)

Copia en `app/_vendor/webstalker/` (no se edita a mano; se actualiza con
`python F:/code/github/lib-webstalker/tools/vendorize.py app/_vendor/`).
Importar con `from app._vendor.webstalker.<módulo> import ...`.
Documentación de cada función: `F:/code/github/lib-webstalker/docs/modulos/<módulo>.md`.

## Regla
Sustituciones sin cambio de comportamiento; las cuatro mejoras marcadas sí lo cambian y traen
pruebas. Las pruebas existentes siguen pasando; si una usa un falso que ya no encaja, se cambia el
falso, nunca el valor esperado. Todo el flujo de Reuters con Playwright (login, sesión, keepalive,
DataDome) queda FUERA: no se toca su lógica. Nunca se automatiza el login de Reuters.

## Sustituciones
1. `ingest/runner.con_reintento` → `retry.retry_call(trabajo, RetryPolicy(INTENTOS, ESPERA_REINTENTO_S,
   factor=1), is_retryable=_merece_reintento, sleep=lambda s: time.sleep(s))` (la lambda mantiene
   vivo el `monkeypatch` de `runner.time.sleep` que usan las pruebas). `_merece_reintento` se queda
   (atributo `reintentable` y, si no, texto), más la regla de la mejora 3.
2. `ingest/keepalive.revisa_atraso`: la comparación «más de `minutos*2` sin señal» →
   `schedule.is_stale(ultima, ahora, timedelta(minutes=minutos), grace_factor=INTERVALOS_DE_GRACIA)`.
   La señal en fichero y el aviso por flanco se quedan.
3. Pausas de cortesía: `HttpAdapter.polite_pause` duerme `jitter.spread_gap(PAGE_DELAY, PAGE_SPREAD)`
   con `PAGE_SPREAD = 1.0`; Getty tras cada ficha, `spread_gap(DETAIL_DELAY, DETAIL_SPREAD)` con
   `DETAIL_SPREAD = 0.5`. Así dejan de ser un metrónomo exacto (el mínimo no baja).

## Mejoras
### M1. Jitter en el refresco global (`app/scheduler.py`)
Hoy el trigger `interval` dispara siempre en la rejilla exacta ancla + n·intervalo (06:00, 18:00…).
- El trabajo `REFRESH_JOB_ID` pasa a trigger `date`, reprogramado en cadena SOLO desde el final de
  `_run_all_job` (en `finally`, aunque falle), con `_program_next_refresh(tras_disparo=True)`.
  `reschedule()` (arranque o cambio de ajustes) también programa, pero sin `tras_disparo`.
- `_next_slot(now, anchor, interval)`: primer instante de la rejilla estrictamente posterior a
  `now` (función pura, hora local naive como hoy).
- **Ancla fija**: `_anchor(hh, mm)` usa la fecha fija 2026-01-01, para que una cadencia que no
  divide 24 h (p. ej. 7 h) no reinicie la rejilla a medianoche.
- **`tras_disparo`**: solo al reprogramar desde el propio job se salta el slot que acaba de sonar
  (`slot - now <= jitter`), porque el adelanto lo dejó dentro de la ventana. Desde `reschedule()`
  NO se salta: un arranque a diez minutos de un slot no puede perderlo.
- `run_all_now` corre el cuerpo del lote (`_run_all_body`) y NO reprograma la cadena; el cuerpo va
  separado de `_run_all_job` justo para eso.
- Disparo = `slot - timedelta(seconds=jitter.spread_gap(0, refresh_jitter_minutes*60, rand))`.
  Solo hacia antes: las fotos nunca llegan más tarde de lo que el dueño espera. Si el disparo cae
  en el pasado o a menos de 60 s de `now`, se usa `slot`.
- Config nueva `refresh_jitter_minutes` (entero, por defecto 20, 0 lo apaga, validado ≥ 0) en
  `app/config.py` y en `config.example.yaml`, con su comentario. Si no es **menor que el
  intervalo**, se acota a la mitad con aviso en el log (`_jitter_minutos`).
- Pruebas: `_next_slot` en varios casos (antes del ancla, justo en el slot, intervalos en días);
  con `rand` fijo el disparo es `slot - 20 min · u`; con 0 minutos, el slot exacto; tras correr el
  trabajo queda programado el siguiente; `run_all_now` no reprograma; el ancla es fija; el jitter
  mayor que el intervalo se acota a la mitad.

### M2. Un 429/403 no se reintenta a los 15 s: retroceso por agencia
- `fetcher.fetch`: sus reintentos internos solo repiten fallos sin respuesta (timeout, status 0),
  5xx, un **200 con el cuerpo vacío** y un **3xx final que curl no pudo seguir**; un 403, 404 o 429
  lanza `FetchError` en el primer intento. Si `stdout` viene vacío, `FetchError` lleva
  `proc.stderr[:200]` como detalle. `FetchError` gana `retry_after: str | None`: el `--write-out`
  añade `%header{retry-after}` (curl ≥ 7.84) en una línea más; `_split_response` tolera que falte
  esa línea o que un curl viejo imprima el marcador `%header{...}` literal, y entonces queda `None`.
- `HttpAdapterError` (y la conversión en `http_base.get_html` y en la llamada JSON de AP) conserva
  `status` y `retry_after` de la `FetchError`.
- Módulo nuevo `app/ingest/agency_backoff.py`: estado por agencia en `data_dir/agency_backoff.json`
  (`{"<agencia>": {"level": int, "blocked_until": iso|null, "last_block_at": iso|null,
  "last_status": int|null}}`, escritura atómica tmp + `os.replace`; fichero ilegible = sin estado,
  con aviso en el log). Política `backoff.STORE_LADDER` (30 min → 24 h, se reinicia con un éxito).
  Funciones: `blocked_until(agency, now) -> datetime | None`,
  `register_block(agency, now, retry_after, status=None)` (usa `classify.parse_retry_after` como
  `min_delay`; `status` queda guardado), `ultimo_status(agency) -> int | None`,
  `register_success(agency)`. Reloj en UTC con zona.
- `http_base`: todas las peticiones de una agencia guardan un hueco mínimo antes de salir
  (`REQUEST_GAP`/`REQUEST_SPREAD`, clave `PACE_KEY`; Getty y AFP comparten clave y hueco de 2,5 s
  + 0,8 s, ~20 peticiones/min). Un 429/403 deja en el log de `http_base` el código y la URL.
- `alerts`: un fallo leve (solo 429) no avisa la primera vez; queda `sospecha` y el segundo lote
  fallido seguido manda el aviso. Un 403 u otro error avisa igual que siempre.
- `runner`: antes de pedir una búsqueda de una agencia HTTP (AP, Getty), si la agencia está
  bloqueada no hace red y deja un `RunLog` de error «<agencia> en retroceso hasta HH:MM (hora
  local) tras un <código>». Si la búsqueda lanza un error cuyo `status` clasifica
  (`classify.classify_status`) como `RATE_LIMITED` o `BLOCKED`: `register_block`, no se reintenta
  y el `RunLog` lo dice. Un bloqueo durante **fichas o descargas** (Getty `_comp_url`, descarga de
  una foto) también anota el bloqueo y **corta el resto de descargas** de ese lote: sube la
  excepción y se anota UNA sola vez. `register_success` solo al terminar la búsqueda **entera** sin
  bloqueo, descargas incluidas.
- `getty._has_results` y `_comp_url` **relanzan** el error si `status` clasifica como
  `RATE_LIMITED`/`BLOCKED`: no prueban la consulta sin acentos ni caen al comp de 612 golpeando el
  muro; un fallo suelto no bloqueante sí se tolera como antes.
- El resto de búsquedas de la misma agencia en el mismo lote se saltan sin red.
- Reuters (Playwright) no pasa por aquí: no consulta ni anota el retroceso.
- Pruebas: 429 con `Retry-After: 3600` → agencia bloqueada 1 h y la segunda búsqueda de AP del
  lote no llama al fetcher y hereda el código (`bloqueo_status`); 403 → 30 min; un 403 al bajar una ficha corta el resto y bloquea 30
  min; éxito tras vencer → nivel 0; Reuters no toca el retroceso; un 500 sigue reintentándose como
  hoy; el fetcher no repite un 429/403/404 pero sí un 200 vacío o un 3xx final; `_split_response`
  sin la línea del `Retry-After` y con el marcador literal de curl viejo.

### M3. User-Agent de Chrome al día (`fetcher`)
- `USER_AGENT` fijo (Chrome 126) → `current_user_agent()`:
  `headers.chrome_user_agent(headers.resolve_chrome_major(data_dir/"chrome_version.json", fetch=..., now=...).major)`.
- El `fetch` que se pasa pide la API de Google con el mismo curl pero con el User-Agent estimado
  (`chrome_user_agent(estimate_chrome_major(hoy))`), sin reintentos, `timeout=15`, para no entrar en
  recursión. Si la resolución trae `error`, aviso en el log una vez por resolución.
- **Memo del estimado**: sin red o con la API caída, el User-Agent estimado se recuerda en proceso
  1 h (`ESTIMATED_UA_TTL_S`), para no volver a pedir a Google en cada fetch ni repetir el aviso.
  Una resolución buena lo olvida.
- La caché es semanal: en el uso normal no hay petición extra salvo una a la semana.
- Pruebas: con caché fresca no se llama a curl para la API; sin caché y curl falso que devuelve el
  JSON de ejemplo, el User-Agent lleva `Chrome/154.0.0.0`; con curl que falla, el estimado, que se
  memoiza y no repite el aviso dentro de la hora.

## Documentación (convención del proyecto: comportamiento cambiado → todo junto)
- `MANUAL.md`, `README.md`, `README.es.md`: refresco con adelanto aleatorio de hasta
  `refresh_jitter_minutes`; retroceso por agencia ante 429/403; User-Agent automático.
- `config.example.yaml`: `refresh_jitter_minutes`.

## Comandos
- Pruebas: `python -m pytest -q -p no:cacheprovider`
  (hoy 246 en verde).
