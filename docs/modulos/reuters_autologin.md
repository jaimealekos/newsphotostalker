# Módulo: login automático de Reuters cuando cae la sesión

Nivel: normal. Ficheros: `app/ingest/reuters_autologin.py` (nuevo), `app/config.py`,
`app/alerts.py`, `app/ingest/keepalive.py`, `app/ingest/reuters.py` (solo el texto
de `SinSesionError`), `app/ingest/live_base.py` (solo el docstring). Pruebas:
`tests/test_reuters_autologin.py` (nuevo) y ajustar las que cambien
(`tests/test_keepalive_renovacion.py`, `tests/test_sesion_confirmada.py`).

## Para qué
Hasta hoy, cuando la sesión de Reuters cae, un humano la rehace por noVNC. El
dueño quiere que la app la rehaga sola para ver si así sobrevive sin él. En agosto
de 2026 un re-login automático baneó la cuenta por IP: se lanzaba desde **cada
búsqueda y cada keep-alive** mientras la sesión estaba caída, contra el muro de
DataDome, y acumuló intentos fallidos. Este módulo existe para que eso no se repita:
**un intento por caída confirmada, solo desde el keep-alive, nunca tras un fallo
hasta que un humano entre a mano, y nunca con el captcha a la vista.**

## Configuración (`app/config.py`)
- `reuters_autologin: bool = False` (clave de nivel superior). Apagado por defecto.
- `reuters_autologin_pausa_horas: int = 24`: horas mínimas entre dos intentos,
  salga como salga el anterior.
- Credenciales: `agencies.reuters.username` y `password` (ya existen en
  `AgencyCredentials`; `has_login`).
Los dos campos nuevos van en `Settings` con comentario, y se leen en el cargador
igual que `reuters_keepalive_minutes`.

## Estado en disco
`data/reuters_autologin.json`: `{"ultimo_intento": iso, "resultado": str, "detalle": str}`.
Se escribe **antes** de teclear nada (si el proceso muere a medias, el intento
cuenta) y se actualiza con el resultado al acabar. Errores de disco: `log.warning`,
y si no se pudo escribir el intento previo, **no se intenta** (sin registro no hay
freno).

## Interfaz (`app/ingest/reuters_autologin.py`)
Constantes documentadas: `LOGIN_URL = "https://www.reutersconnect.com/login"`,
`SEL_USUARIO = "input[name='username']"`, `SEL_ENVIAR = "button[type='submit']"`
dentro de `form[name='signIn']` para el primer paso, `SEL_CLAVE = "input[type='password']"`,
`SEL_RECHAZAR_COOKIES = "#onetrust-reject-all-handler"`, y las esperas en ms.
(Página vista el 27-10-2026: formulario `signIn` con `username` y botón «Continue»;
el paso de la contraseña está en `auth.thomsonreuters.com`, como en julio.)

`@dataclass Resultado: estado: str; detalle: str`, con `estado` en:
`ok`, `desactivado`, `sin_credenciales`, `pausa`, `bloqueado`, `captcha`, `error`, `fallo`.

`puede_intentar(settings) -> Resultado | None` — None si se puede intentar; si no,
el motivo:
1. `reuters_autologin` falso → `desactivado`.
2. Sin `has_login` → `sin_credenciales`.
3. Estado en disco que existe pero no se lee, o último resultado `fallo`,
   `en_curso` o `clave_enviada` (desenlace desconocido: el proceso murió a mitad), y
   **no** hay login posterior anotado en
   `reuters_sesion.json` (`ultimo_login_humano` más reciente que `ultimo_intento`)
   → `bloqueado` («falló el último login automático; no se reintenta hasta que
   entres a mano»).
4. `ultimo_intento` hace menos de `reuters_autologin_pausa_horas` → `pausa`.

`error` (algo falló antes de enviar la contraseña) no bloquea: solo frena la pausa.
Es una excepción consciente: Reuters no cuenta como intento lo que no lleva
contraseña, y bloquear ahí dejaría el login automático muerto por un tropiezo de
página.

`intenta_login(settings, adapter) -> Resultado` — usa la página del adaptador ya
abierto (el keep-alive tiene el lock). Primero `puede_intentar`; si da motivo, lo
devuelve sin tocar la página. Si no:
1. Anota el intento (`resultado: "en_curso"`).
2. `goto(LOGIN_URL)`, espera; pulsa «Reject All» de las cookies si está.
3. Si `adapter._datadome_challenge()` → `captcha`, **sin teclear nada**.
4. Rellena el usuario, envía, espera al campo de contraseña (timeout de
   Playwright de la configuración). Si aparece el captcha → `captcha`. Si no
   aparece el campo → `error` (aún no se envió contraseña).
5. Rellena la contraseña, envía. Desde aquí, todo desenlace que no sea `ok` es
   `fallo` (Reuters lo cuenta como intento).
6. Espera a volver a `reutersconnect.com`, `goto(ALL_URL)`, espera
   `ESPERA_TRAS_RECARGA_MS` y `adapter.estado_sesion() == "viva"` → `ok` y
   `keepalive.marca_login_humano(settings, via="login automático")`. Si no → `fallo`.
7. Cualquier excepción: `error` antes del paso 5, `fallo` después. Nunca se propaga.
8. Guarda el resultado en el estado. **La contraseña no sale jamás en logs, avisos
   ni `detalle`**; el usuario tampoco.

## Enganche en el keep-alive (`keepalive.py`)
Solo en la rama de **caída confirmada** (la que hoy manda el aviso
«la sesión de Reuters ha caducado»), antes de avisar, y también en el caso «sin
sitio donde anotar la sospecha» que avisa ya: `r = reuters_autologin.intenta_login(settings, adapter)`.
- `ok`: `marca_senal(motivo="login automático")`, `alerts.vigila(CLAVE_SESION, True, …)`,
  `olvida_sospecha` (la caída era real: no se llama «falsa»), `log.warning` con los
  días que aguantó la sesión anterior (calcularlo **antes** de intentar, tras
  `anota_caida`: la vida acaba en la primera caída confirmada), y aviso informativo
  `alerts.informa(settings, "[newsphotostalker] sesión de Reuters rehecha sola",
  "La sesión aguantó X días; el login automático la ha rehecho.")`. No se manda el
  aviso de caducada.
- Cualquier otro: el aviso de caducada de siempre, con una línea más:
  `Login automático: <estado> — <detalle>.` Y la coletilla final «El login no se
  automatiza a propósito…» se sustituye, cuando `reuters_autologin` está activo,
  por «El login automático solo se intenta una vez por caída y nunca tras un fallo
  o con el captcha a la vista.» Con `desactivado`, la línea de login automático no
  aparece y el texto queda como hoy.

La búsqueda (`ReutersAdapter.login()`) **no** intenta nunca el login: su
`SinSesionError` solo cambia la última frase cuando `reuters_autologin` está activo:
«El keep-alive intentará rehacerla una vez.» en lugar de «El login no se
automatiza: Reuters bloquea la cuenta si se intenta.»

## `alerts.informa(settings, asunto, mensaje) -> None`
Envía un aviso suelto por el webhook (sin máquina de flancos), si los avisos están
activos. Usa `_post`.

## Criterios de aceptación (pruebas, sin red: página falsa)
1. Desactivado o sin credenciales: no toca la página.
2. Captcha en el login: no rellena ningún campo; resultado `captcha`.
3. Éxito: rellena usuario y clave en ese orden, devuelve `ok`, anota login con
   `via="login automático"`.
4. Fallo tras enviar la clave → `fallo`; un segundo `intenta_login` (aun pasada la
   pausa) → `bloqueado` sin tocar la página; tras `marca_login_humano` posterior,
   vuelve a poder intentar.
5. Pausa: un intento hace menos de N horas → `pausa` sin tocar la página.
6. El intento se anota antes de teclear (estado `en_curso` visible si la página
   lanza a mitad) y una excepción tras la clave da `fallo`.
7. La contraseña no aparece en ningún mensaje de log (caplog) ni en el `detalle`.
8. Keep-alive: caída confirmada + autologin `ok` → no se manda el aviso de
   caducada, se rearma el canal y sale `informa`; autologin `captcha` → aviso de
   caducada con la línea «Login automático: captcha».
9. La búsqueda (`login()` del adaptador) nunca llama a `intenta_login`.
