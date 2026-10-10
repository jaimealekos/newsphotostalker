# Módulo: registro de las cookies de acceso de Reuters

Nivel: normal. Fichero: `app/ingest/cookies_auth.py` (nuevo) y su llamada desde
`app/ingest/keepalive.py`. Pruebas: `tests/test_cookies_auth.py` (nuevo) y lo que
haga falta en `tests/test_keepalive_renovacion.py`.

## Para qué
La sesión de Reuters vive de que las cookies de acceso de `auth.thomsonreuters.com`
(`auth0`, `rcp_auth0_ciamToken`, `mexlogin`…, caducan en ~1 día) se renueven
solas. Cuando la sesión muere no queda rastro de cuándo dejaron de renovarse. Este
módulo deja ese rastro para diagnosticar la causa con datos.

## Interfaz
- `anota(settings, context, estado: str) -> None`: lee `context.cookies()` (contexto
  de Playwright), se queda con las de dominio que contenga `thomsonreuters.com` y
  añade una línea JSON a `<data_dir>/reuters_cookies.jsonl`:
  `{"ts": ISO UTC segundos, "estado": estado, "cookies": {nombre: caducidad ISO UTC o null si es de sesión}}`.
  NUNCA guarda el valor de ninguna cookie. Conserva solo las últimas
  `MAX_ENTRADAS = 500` líneas (constante documentada: ~3 semanas a una por hora).
  Cualquier fallo (contexto sin `cookies`, disco) se registra con `log.warning` y
  no se propaga: es un extra, nunca tumba el keep-alive.
- `resumen(settings) -> str`: frase para el aviso de sesión caída, o "" si no hay
  historial. Recorre el historial y localiza la última entrada en la que cambió la
  caducidad de alguna cookie respecto a la anterior (= renovación vista). Ejemplo:
  «Última renovación vista de las cookies de acceso: 2026-10-09T04:00Z (caducaban
  2026-10-10T04:00Z). Última comprobación con cookies de acceso: 2026-10-10T04:00Z.»
  Si nunca cambió: dice desde cuándo hay registro y que no se vio ninguna renovación.
  Si en la última entrada no hay ninguna cookie de acceso, lo dice también.

## Integración en keepalive
En `_keepalive_locked`, tras clasificar (`estado` final: viva, challenge o caida),
`cookies_auth.anota(settings, adapter.page.context, estado)`. En la rama de sesión
caída, el texto del aviso y el `log.warning` añaden `cookies_auth.resumen(settings)`.

## Aceptación
1. Contexto falso con cookies de dos dominios: solo se anotan las de thomsonreuters, sin valores.
2. Con 501 anotaciones quedan 500, las más nuevas.
3. `resumen` señala la última renovación correcta en un historial con una renovación y luego caducidades fijas; "" sin fichero.
4. `anota` con un contexto que lanza excepción no lanza.
5. Keep-alive con sesión caída: el aviso incluye el resumen.
