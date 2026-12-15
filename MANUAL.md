# newsphotostalker — Manual

Versión 1.3.0. Resumen en [README](README.es.md).

## Índice

1. [Instalación](#1-instalación)
2. [Arranque](#2-arranque)
3. [Panel](#3-panel)
4. [Grupos](#4-grupos)
5. [Búsquedas](#5-búsquedas)
6. [Refresco](#6-refresco)
7. [Retroceso ante bloqueos](#7-retroceso-ante-bloqueos)
8. [Módulo de descarga propio](#8-módulo-de-descarga-propio)
9. [Histórico y retención](#9-histórico-y-retención)
10. [Reuters](#10-reuters)
11. [Modo mock y live](#11-modo-mock-y-live)
12. [Resolución](#12-resolución)
13. [Cuenta](#13-cuenta)
14. [Avisos](#14-avisos)
15. [Estructura](#15-estructura)
16. [Averías](#16-averías)

## 1. Instalación

### Paquete

Descomprimir el paquete de la [release](../../releases). Sin instalador. Python
y Playwright incluidos. Windows: `newsphotostalker.bat`. Sin ventana: el
programa reside en el icono junto al reloj (abrir panel, salir).

`newsphotostalker (consola).bat`: mismo arranque con consola visible.

Ficheros creados en el primer arranque:

| Ruta | Contenido |
|---|---|
| `config.local.yaml` | configuración editable |
| `data/app.db` | base: búsquedas, fotos indexadas, cuenta |
| `data/media/` | imágenes, por agencia y búsqueda |
| `data/browser/` | perfil de navegador, sesión de Reuters |
| `data/newsphotostalker.log` | registro |

Copia de seguridad o traslado: copiar la carpeta. Requiere permiso de
escritura; no descomprimir en `C:\Archivos de programa`.

Registro: una línea por suceso, con fecha y hora. Rota a 10 MB; guarda 5
(`.log.1` … `.log.5`). Escrito en `data/` también bajo Docker; sobrevive a la
recreación del contenedor.

Navegador para Reuters: Google Chrome instalado; si falta, Microsoft Edge. La
pantalla de ajustes indica cuál se usa.

### Código

Requisitos: Python 3.12; Chrome para Reuters en modo live.

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m playwright install chromium
cp config.example.yaml config.local.yaml
```

`config.local.yaml` fuera del control de versiones. Modo inicial: `mock`.

## 2. Arranque

```bash
python -m scripts.seed        # tres búsquedas de ejemplo
uvicorn app.main:app          # http://127.0.0.1:8000
```

Windows: `arrancar_servidor.bat` (servidor + navegador; cerrar la ventana
detiene el servidor).

Usuario inicial: `admin` / `admin`. Cambio en `ajustes → tu cuenta`.

## 3. Panel

- Portada: lista de búsquedas. Por fila: luz de novedades (verde: fotos nuevas
  desde la última apertura de esa búsqueda; gris: ninguna; ⏸: pausada), fecha
  de la última novedad, agencia, acciones (↻ ejecutar, ✎ editar).
- Calendario de resultados: icono junto a la luz de cada búsqueda. Abre el mes
  actual; los días con fotos llevan una barra roja bajo el número y, al pasar
  el ratón, cuántas son. Las flechas `‹`/`›` cambian de mes.
- Vista de búsqueda: galería paginada con pie, autor, crédito y fecha. Al pie
  de la última página: ⤓ Rellenar histórico.
- `ajustes`: refresco global, fotos por página, cuenta, sesión de Reuters.

Luz de novedades: marca de «visto» por búsqueda, en la base. Se apaga al abrir
esa búsqueda; la portada no apaga nada. Independiente del navegador.

Columna «última novedad»: fecha de la foto más reciente; solo con la luz
encendida. Al pasar el ratón: fecha de entrada en el panel.

## 4. Grupos

Toda búsqueda pertenece a un grupo. Sin grupo asignado: «Sin grupo» (destino
de las nuevas y de las huérfanas).

Edición: botón `Grupos y orden`.

- Arrastrar una fila la coloca; soltarla bajo otro rótulo la cambia de grupo.
- Arrastrar un rótulo mueve el grupo entero.
- `+ Grupo`: grupo nuevo; nombre en el propio campo.
- `✕`: elimina el grupo. Sus búsquedas pasan a «Sin grupo»; no se borran.
- Guardado inmediato al soltar o escribir («Guardado ✓»).
- `✓ Hecho`: fin de la edición.

Cambio de grupo también desde `✎ Editar`, campo *Grupo*. Grupos y orden se
guardan en la cuenta. Sin autorrefresco durante la edición.

Feed de grupo: pulsar el nombre del grupo. Todas las fotos de sus búsquedas, de
la más nueva a la más antigua. Cabecera con enlaces a cada búsqueda. No apaga
ninguna luz; las fotos no vistas van destacadas.

Migración desde 1.2: cada separador pasa a grupo con las búsquedas que tenía
debajo; lo anterior al primero, a «Sin grupo». Separadores sin rótulo: «Sin
título».

## 5. Búsquedas

`+ Nueva búsqueda`. Campos:

| Campo | Valor |
|---|---|
| Nombre | opcional; se genera si falta |
| Agencia | AP, Reuters, AFP (vía Getty), Getty |
| Tipo | Fotógrafo / Búsqueda de texto |
| Consulta | nombre o términos |
| Retención | meses o MB |
| Activa | entra en el refresco global |

Sintaxis por agencia:

| Agencia | Fotógrafo | Texto |
|---|---|---|
| AP | `photographer.name:"…"`, exacto | términos libres (p. ej. `APTOPIX`) |
| Getty / AFP | nombre de artista exacto y completo | frase libre |
| Reuters | nombre completo; solo fotos con esa firma; acentos indiferentes | frase libre |

Getty (`artistexact`): nombre completo. Un nombre parcial puede no coincidir o
dar un homónimo (*Pablo Blázquez Domínguez*, no *Pablo Blázquez*). Acentos:
reintento automático sin ellos.

Getty se consulta en `gettyimages.es`. `gettyimages.com` responde 403
(Cloudflare) desde el 30-10-2026. Mismos resultados. Si `.es` se bloquea: error
en Getty y AFP y retroceso de la agencia.

## 6. Refresco

Global: todas las búsquedas activas en un lote. Ajustes: intervalo (horas o
días) y hora de inicio, en la zona horaria del proceso (Docker: `TZ`, UTC por
defecto; ver deploy/README.md). Mínimo: 24 h. Un intervalo menor se rechaza en el
panel; uno menor guardado en la base se sustituye por 24 h, con nota en el
registro.

- ↻ en portada o vista: una búsqueda.
- `Actualizar todas ahora` en ajustes: lote completo. No altera el siguiente
  disparo programado.

Cada ejecución baja solo novedades. Primer llenado: relleno de histórico.

Adelanto aleatorio: hasta `refresh_jitter_minutes` (20; 0 lo anula), solo hacia
antes. Si iguala o supera el intervalo, se limita a la mitad, con nota en el
registro.

## 7. Retroceso ante bloqueos

HTTP 429 o 403 de AP, Getty o AFP: agencia en retroceso de 30 min a 24 h; un
escalón por bloqueo; vuelta a cero al primer éxito de esa agencia. Durante el
retroceso, el lote la salta sin tocar la red. Bloqueo a mitad de descarga: se
cortan las descargas restantes del lote y el cursor de la búsqueda no avanza:
la pasada siguiente recoge las que faltaron. Si una agencia queda en retroceso, sus
búsquedas fallidas se reintentan solas al acabar el retroceso (hasta 3 veces,
nunca más tarde del siguiente refresco). Pausas entre páginas y fichas con
componente aleatorio.

Además, todas las peticiones de una misma agencia guardan un hueco mínimo:
Getty y AFP, 2,5 s (unas 20 por minuto). Es lo que evita la ráfaga de fichas y
fotos que se lleva un 429 (Getty, 12-12-2026: 9 fotos en 18 s). El registro del
servicio anota código y URL de cada petición bloqueada.

Además, Getty y AFP comparten un tope de `getty_fichas_por_hora` fichas grandes
por hora (20 por defecto, ventana deslizante de 3600 s persistida en
`data/getty_fichas.json`): agotado el tope no se pide la ficha y se guarda el
comp de 612 del listado; `0` = nunca se piden fichas (todo a 612).

User-Agent de Chrome: versión tomada de la API de Google, caché semanal. Sin
red: estimación por calendario, por detrás de la real; reintento como mucho
cada hora.

## 8. Módulo de descarga propio

Getty y AFP pueden pedir con un módulo Python en vez de curl.
`config.local.yaml`: `agencies.getty.fetcher: mio.py` (relativo a `data_dir`;
en Docker, dentro de `data/`). Interfaz:

```python
def fetch(url: str, timeout: int) -> tuple[int, bytes]:
    ...  # (código HTTP, cuerpo)
```

- 403/429 devueltos: retroceso normal.
- Fichero ausente, sin `fetch` o con excepción: la búsqueda falla con error que
  nombra el módulo.
- Dependencias del módulo: instaladas aparte (en Docker, en la imagen).
- Sin el ajuste: curl.

## 9. Histórico y retención

La retención fija lo conservado, no lo descargado. Relleno hacia atrás hasta el
límite: `⤓ Rellenar histórico`, al pie de la última página. En segundo plano;
progreso en `actividad`.

Política por búsqueda, aplicada al final de cada ejecución:

- Por tiempo: últimos *N* meses.
- Por espacio: total bajo *N* MB.

La purga borra ficheros y registros.

## 10. Reuters

Reuters Connect exige sesión y está tras DataDome. Navegador real con perfil
propio de la aplicación. Entrada manual, una vez:

- Panel: `ajustes → sesión de Reuters → iniciar sesión en Reuters`.
- Línea de órdenes: `python -m scripts.login_reuters` (Windows:
  `login_reuters.bat`).

Ventana de navegador en la página de login. Email, contraseña y CAPTCHA si
aparece. Al cerrar la ventana: comprobación y guardado en `data/browser/reuters`.
Única ventana del programa; las búsquedas van en headless.

Por defecto el programa no teclea la contraseña y no la necesita en ningún
fichero. Motivo: Reuters bloquea cuentas tras intentos automatizados fallidos
(agosto de 2026, re-login en bucle).

### Keep-alive

Búsqueda mínima cada `reuters_keepalive_minutes` (60; 0 lo anula). Renueva el
token. La sesión caduca igualmente (semanas; el programa mide la duración). La
caducidad se notifica en el panel y por webhook.

### Login automático

Opcional: `reuters_autologin: true` y `username`/`password` en
`agencies.reuters`. Tras caída confirmada por el keep-alive:

- Solo desde el keep-alive; nunca desde una búsqueda.
- Un intento por caída; como máximo uno cada `reuters_autologin_pausa_horas` (24).
- CAPTCHA a la vista: no teclea; avisa.
- Contraseña rechazada: bloqueado hasta una entrada manual.

Éxito: aviso «sesión de Reuters rehecha sola», con la duración de la anterior.
Fracaso: aviso de sesión caducada con la causa.

### Login asistido (Docker)

Login automático detenido por CAPTCHA: el aviso lleva enlace
`<panel_url>/reuters/asistido` (sin `panel_url`, solo la ruta). La página abre
noVNC. El usuario resuelve el CAPTCHA; el programa teclea usuario y contraseña,
detecta la entrada, guarda y avisa. El asistido abre Chrome sin Playwright
(conectado por CDP) porque DataDome bloquea en el login al Chrome lanzado por
Playwright.

- Nunca teclea con CAPTCHA a la vista.
- Contraseña enviada como mucho una vez por flujo. Con el login automático
  bloqueado, solo se rellena el usuario.
- Un flujo a la vez; duración máxima `reuters_asistido_minutos` (15). Las
  búsquedas esperan mientras dura.
- x11vnc solo en localhost, contraseña aleatoria por flujo (en el botón del
  panel, no en el aviso). Puerto 6080 publicado en `docker-compose.yml`.
  `novnc_url` si la URL no es `http://<host del panel>:6080/vnc.html`.

### Servidor Docker sin pantalla

```bash
sh deploy/docker/login_novnc.sh
```

Construye la imagen, detiene el servicio, imprime `http://<servidor>:6080/vnc.html`.
Entrar en Reuters por esa dirección; pulsar Intro en la terminal. Comprobación y
guardado automáticos. El servicio se reanuda al salir (también con error o
Ctrl+C).

Sin Docker ni pantalla: entrar en otra máquina, `exportar sesión`; en el
servidor, `importar sesión`. Fichero portable entre Windows, macOS y Linux.

### Bloqueo de IP

DataDome puede bloquear la IP del servidor: «El acceso está restringido
temporalmente». No es CAPTCHA; no se puede pasar. Solo cuenta si la página
entera es el muro; un marco de DataDome con ese texto sobre una página que
Reuters sí sirve (el formulario de login) es sesión caída, no bloqueo de IP.
Al detectarlo (keep-alive, búsqueda o login asistido):

- Reuters sin tocar durante `reuters_bloqueo_pausa_horas` (entero ≥ 1; 24).
- Un aviso: «Reuters ha bloqueado la IP del servidor».
- Búsquedas de Reuters: fallo inmediato, «Reuters ha bloqueado la IP; espera
  hasta <hora>»; sin aviso de avería de agencia. Login asistido inactivo.
- Estado en `data/reuters_bloqueo.json`; caduca solo; no se prolonga. Fichero
  ilegible: pausa activa hasta 24 h desde su modificación.

Bloqueo por reputación de IP sin pausa vigente: esperar (minutos a horas) o
entrar desde otra red y trasladar la sesión.

Notas:

- `playwright.executable_path: null`: en Windows se toma Chrome o Edge
  instalado.
- Perfil en unidad de red: Chromium no arranca. `playwright.user_data_dir` en
  ruta local.

## 11. Modo mock y live

Clave `mode` de `config.local.yaml`:

- `mock`: fotos sintéticas, sin red.
- `live`: adaptadores reales. Reuters requiere sesión previa.

## 12. Resolución

Se guarda la mayor previsualización sin licencia:

| Agencia | Guardada | Miniatura | Límite |
|---|---|---|---|
| Getty / AFP | 2048 px, marca de agua | 612 px | mayor comp publicado |
| AP | 1024 px, marca de agua | igual | rendición `main` da 403 sin licencia |
| Reuters | 640 px | igual | no hay otra accesible |

Getty: la URL del listado (612 px) va firmada con su tamaño; `s=2048x2048` da
400. El comp grande, firmado aparte, solo en la ficha: una petición extra por
foto nueva. Si falla, se guarda la de 612 px.

AP: rendición `main` (5000 px), 403 sin licencia. Reuters: tamaño firmado en la
ruta; 1024 o 2048 dan 403. La ruta `/watermark/…/800x800` de la ficha, sin
firma, da 403.

Retención por espacio: una foto de Getty ocupa ~1 MB (antes ~50 KB).

Ficha: imagen a resolución real, nunca ampliada. Reducida si no cabe; clic para
tamaño nativo.

## 13. Cuenta

Un solo usuario. `ajustes → tu cuenta`: nombre y contraseña. Contraseñas con
PBKDF2. Sesión por cookie firmada, opción «recordar».

Cambio de contraseña: actual y nueva dos veces. Cierra todas las sesiones del
usuario, en todos los navegadores, «recordar» incluidas; redirige a `/login`.
Mecanismo: la firma de la cookie incluye el hash de la contraseña. Cambiar solo
el nombre no cierra sesiones.

Actualización a 1.3: las sesiones previas se cierran una vez.

## 14. Avisos

Opcional. `alerts.webhook_url`: POST JSON `{subject, message}`. Disparo por
flanco: un aviso al primer fallo tras funcionar; silencio mientras dure;
rearme al recuperarse. Excepción: un fallo que solo sea un 429 (la agencia
pidiendo ritmo) no avisa la primera vez; si el lote siguiente vuelve a fallar,
entonces sí. Un 429 se cura solo y el correo no daba nada que hacer.

| Aviso | Condición | Filtro `alerts.agencies` |
|---|---|---|
| «_agencia_ ha dejado de funcionar» | refresco global con alguna búsqueda fallida en la agencia | sí (defecto: Reuters) |
| «la sesión de Reuters ha caducado» | caída confirmada; incluye días de duración (login → primera caída) | no |
| keep-alive sin señales | planificador o navegador detenidos | no |

Confirmación de caída: espera a que la página vuelva del login, recarga,
comprueba; aviso solo si el keep-alive la ve caída en dos pasadas seguidas.
Una búsqueda de Reuters correcta en el mismo refresco anula los fallos de «no
hay sesión» de las demás.

Sin webhook propio: [ntfy.sh](https://ntfy.sh), sin cuenta.

```yaml
alerts:
  enabled: true
  webhook_url: "https://ntfy.sh/UN-TEMA-SECRETO?tpl=yes&t={{.subject}}&m={{.message}}"
```

El tema hace de contraseña: largo e impredecible. Reenvío por correo: cuenta
gratuita de ntfy; añadir `&email=tu@correo.com&auth=<token en base64>`.
`alerts.postdata`: texto añadido al final de todos los avisos.

## 15. Estructura

```
app/
  config.py     configuración y credenciales (YAML + entorno)
  database.py   motor y sesión SQLAlchemy (SQLite, WAL)
  models.py     User, Search, SearchGroup, Asset, RunLog, AppSettings
  storage.py    ficheros en disco
  retention.py  purga por tiempo / espacio
  scheduler.py  refresco global (APScheduler), ejecución manual, histórico
  services.py   lógica del panel
  alerts.py     avisos por flanco
  registro.py   registro en data/, rotativo
  main.py       aplicación FastAPI (panel, actividad, ajustes, API JSON)
  ingest/
    base.py, http_base.py, live_base.py   bases de adaptador
    ap.py, getty.py, reuters.py, mock.py  adaptadores
    runner.py           una ejecución o relleno de histórico
    keepalive.py        mantenimiento de la sesión de Reuters
    reuters_autologin.py, reuters_asistido.py   login automático y asistido
  _vendor/webstalker/   refresco, retroceso, cabeceras (librería común)
scripts/  seed.py · run_once.py · login_reuters.py
tests/    pruebas
```

API JSON (con sesión): `GET /api/status`, `GET /api/searches`.

## 16. Averías

| Síntoma | Causa | Acción |
|---|---|---|
| Reuters: «la sesión ha caducado» | sesión perdida | repetir login |
| Reuters: muro de DataDome | bloqueo transitorio | esperar; no reintentar login |
| Reuters: sesión viva, 0 tarjetas en todas las búsquedas | corte de Reuters (27-08-2026, ~4 h; 31-08-2026, ~8 h) | ninguna; se recupera solo. Más de unas horas: posible maqueta nueva (precedente: 01-10-2026) |
| Getty: 0 resultados | nombre inexacto | nombre de artista completo |
| Windows: `spawn UNKNOWN` en Reuters | Chromium de Playwright no arranca headed (SxS) | instalar Chrome; se usa solo |
| Chromium no arranca | perfil en unidad de red | `playwright.user_data_dir` local |
| Pocas fotos en una búsqueda | sin histórico | ⤓ Rellenar histórico |

El mensaje de error de Reuters incluye diagnóstico (título, URL, nodos de
maqueta, extracto de texto) para distinguir corte de cambio de maqueta.
