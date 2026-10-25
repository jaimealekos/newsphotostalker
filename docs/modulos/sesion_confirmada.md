# Módulo: confirmar la caída de la sesión de Reuters antes de avisar

Nivel: normal. Ficheros: `app/ingest/reuters.py`, `app/ingest/keepalive.py`,
`app/ingest/runner.py`. Pruebas: `tests/test_sesion_confirmada.py` (nuevo) y ajustar
las existentes que cambien de comportamiento (`tests/test_keepalive_renovacion.py`,
`tests/test_reuters_estado_busqueda.py`, `tests/test_alerts.py` si hace falta).

## Para qué
El 24-10-2026 a las 07:00 UTC saltaron los dos correos de sesión caída y la sesión
estaba viva. En un minuto, 3 de 7 aperturas del navegador vieron el login (o el
servidor de auth) tras 3-4 s, y las demás iban bien; sin login humano de por medio.
Un solo vistazo (`estado_sesion()` tras una espera fija) bastaba para dar la sesión
por muerta. Sospecha: la web pasa un momento por `auth.thomsonreuters.com` al
renovar el token y la comprobación lo pilla a medio camino. Sin la URL vista no se
pudo confirmar.

Tres capas, de dentro afuera. Ninguna teclea credenciales ni pulsa nada en el
login: solo esperan, recargan la página de inicio y vuelven a mirar.

## Capa 1: el adaptador confirma en la propia página (`reuters.py`)
Constantes documentadas en el módulo:
- `ESPERA_REDIRECCION_MS = 15000`: cuánto se espera a que una redirección por el
  login o el servidor de auth vuelva sola a Reuters Connect.
- `ESPERA_TRAS_RECARGA_MS = 4000`: la misma espera que usa `login()` tras cargar.

Nuevo método `ReutersAdapter.confirma_caida() -> bool`. Se llama SOLO cuando
`estado_sesion()` acaba de dar `"caida"`. Pasos:
1. Anota `self.url_caida` = URL actual sin query ni fragmento
   (`esquema://host/ruta`; la query del servidor de auth lleva estado y no se guarda).
2. Espera hasta `ESPERA_REDIRECCION_MS` a que `_looks_logged_in()` sea cierto
   (`page.wait_for_url` con predicado, o un bucle con `page.wait_for_timeout`; el
   timeout no es un error). Si vuelve: `False`.
3. Si no: `page.goto(URL de /all, wait_until="domcontentloaded")`,
   `wait_for_timeout(ESPERA_TRAS_RECARGA_MS)` y clasifica con `estado_sesion()`.
   Devuelve `True` solo si sigue `"caida"`. Si en el paso 3 la URL vuelve a ser de
   login, `url_caida` se actualiza con la nueva (sin query).
4. Cualquier excepción de Playwright dentro: se registra con `log.warning` y cuenta
   como caída confirmada (`True`). No hay que inventarse una sesión viva.

`self.url_caida` empieza en `None` en el adaptador.

Se usa en:
- `login()`: si `_looks_logged_in()` falla, `confirma_caida()`; si da `False`,
  `return` (sesión viva). Si da `True`, el `SinSesionError` de ahora, con
  « Vista en <url_caida>.» tras la coletilla de duración.
- `_sin_tarjetas()`: con estado `"caida"`, `confirma_caida()`. `True`: el
  `SinSesionError` de ahora con la misma coletilla de URL. `False`: un
  `LiveAdapterError` reintentable que diga que Reuters pasó un momento por el
  login y volvió (con la URL vista), para que el runner reintente a los 15 s.
- El keepalive (capa 2).

## Capa 2: el keepalive avisa solo con dos ticks seguidos caídos (`keepalive.py`)
Una caída confirmada en la página es SOSPECHA; el aviso «la sesión de Reuters ha
caducado» sale solo si el tick siguiente del keep-alive la vuelve a ver caída.
Retraso máximo del aviso real: un intervalo (`reuters_keepalive_minutes`).

- Fichero `<data_dir>/reuters_sospecha.json`: `{"desde": ISO UTC segundos, "url": url_caida}`.
  Funciones pequeñas `_ruta_sospecha`, `anota_sospecha(settings, url)`,
  `sospecha_pendiente(settings) -> dict | None`, `descarta_sospecha(settings, motivo)`.
  Fallos de disco: `log.warning`, nunca tumban el keep-alive (como `marca_senal`).
  JSON corrupto = sin sospecha.
- En `_keepalive_locked`, tras clasificar (también en la rama de la búsqueda de
  calentamiento que reclasifica), si el estado es `"caida"` se llama a
  `adapter.confirma_caida()`; si da `False`, el estado pasa a `"viva"`.
- Estado `"caida"` final:
  - Sin sospecha pendiente: `anota_sospecha`, `marca_senal(motivo="sospecha de sesión caída")`,
    `log.warning` con la URL y «se confirma en el próximo tick». Ni aviso ni
    `alerts.vigila`.
  - Con sospecha pendiente: el aviso de ahora, añadiendo la URL vista y desde
    cuándo se sospechaba. La sospecha se vuelve a anotar con la fecha de ahora (la
    quita la primera prueba de vida).
  - Si `anota_sospecha` no puede escribir (devuelve `False`), se avisa ya: sin
    fichero, cada tick sería el «primero» y la caída real no se avisaría nunca.
  - Una sospecha más vieja que `TICKS_VIGENCIA_SOSPECHA = 2` intervalos se ignora y
    se reemplaza: tras días de muro o de navegador reventado, una caída nueva vuelve
    a necesitar dos ticks seguidos.
  - Si la caída confirmada desmiente (`confirma_caida()` da `False`), se reclasifica
    con `estado_sesion()`: un muro de DataDome en la recarga va a la rama
    `"challenge"`, no a `"viva"`. Si la búsqueda de calentamiento ya lanzó
    `SinSesionError`, no se vuelve a confirmar (ya lo hizo `_sin_tarjetas`).
- Estado `"viva"` (keep-alive) y `sesion_ejercitada(..., ok=True)`: si hay sospecha
  pendiente, `descarta_sospecha` con `log.info` «falsa caída descartada: la sesión
  seguía viva (vista en <url> a las <desde>)», y se borra el fichero.
- `cookies_auth.anota` recibe el estado final, como ahora (`"caida"` también en la
  sospecha).
- La duración («aguantó X días») no cambia: sale de `dias_desde_login_humano`.

## Capa 3: el lote no da por rota la agencia por un `SinSesionError` desmentido (`runner.py`)
- `RunResult` gana `sin_sesion: bool = False`; `_run_search_locked` lo pone a
  `True` cuando la excepción final es `SinSesionError` (import de `live_base`).
- `_avisa_del_lote`: para cada agencia, si al menos una búsqueda del lote salió
  bien, las fallidas con `sin_sesion=True` se quitan del veredicto (la sesión es de
  toda la agencia: no puede estar muerta y servir otra búsqueda en el mismo lote),
  con `log.info` de cuántas se descartaron. Si no quedan fallidas, la agencia
  cuenta como buena. Sin ningún éxito, todo igual que ahora.
- `_avisa_de_un_run` (búsqueda suelta) no cambia.

## Criterios de aceptación (pruebas sin red, con dobles de página)
1. Página que empieza en `auth.thomsonreuters.com/authorize?state=x` y vuelve a
   `/all` durante la espera: `confirma_caida()` da `False`, `login()` no lanza, y
   `url_caida` es `https://auth.thomsonreuters.com/authorize` (sin query).
2. Página que se queda en `/login` tras esperar y recargar: `True`, `login()` lanza
   `SinSesionError` con «Vista en» y la URL.
3. Keepalive: primer tick caído no avisa y deja sospecha; segundo tick caído avisa
   una vez con la URL; un tick viva entre medias descarta la sospecha y el siguiente
   caído vuelve a ser solo sospecha.
4. `sesion_ejercitada(ok=True)` descarta la sospecha.
5. Lote con Reuters [SinSesionError, ok, SinSesionError, ok]: `record_run` de
   reuters con ok=True. Lote con todas SinSesionError: ok=False como ahora. Lote con
   [error genérico, ok]: ok=False como ahora.
6. `_sin_tarjetas` con caída desmentida: error reintentable (no `SinSesionError`).
