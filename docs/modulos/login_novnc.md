# Módulo: login de Reuters por noVNC en Docker, en un paso

Nivel: normal. Ficheros: `deploy/docker/login_novnc.sh` (nuevo), `deploy/docker/Dockerfile`,
`app/ingest/reuters_login.py`, `app/ingest/reuters.py`, `app/ingest/keepalive.py`,
`app/main.py`, `app/templates/settings.html`. Pruebas: `tests/test_reuters_login.py` y las
que toquen los textos.

## Para qué
En el contenedor normal el botón «iniciar sesión en Reuters» del panel no sirve
(Chrome como root sin `--no-sandbox` muere al instante y no hay pantalla). Lo que
funciona es la imagen noVNC, que hoy exige cinco órdenes a mano.

## Piezas
1. `deploy/docker/login_novnc.sh`, para el anfitrión (POSIX sh, `set -eu`), se lanza
   desde la carpeta del proyecto (o hace `cd` a la carpeta padre de `deploy/`):
   - construye la imagen: `docker build -t newsphotostalker-vnc -f deploy/docker/Dockerfile.vnc deploy/docker`;
   - para el servicio: `docker compose stop` (una sola instancia de navegador sobre el perfil);
   - `trap` que vuelve a levantarlo (`docker compose start`) al salir, también con error o Ctrl+C;
   - imprime la URL `http://$(hostname):6080/vnc.html` y qué hacer;
   - `docker run --rm -it --init --shm-size=1g -p 6080:6080 -v "$PWD/data":/srv/app/data -v "$PWD/config.local.yaml":/srv/app/config.local.yaml:ro newsphotostalker-vnc`
     (interactivo: `scripts.login_reuters` pide Intro en esa terminal);
   - código de salida = el del contenedor.
   Comentarios en castellano, como `with-novnc.sh`.
2. `Dockerfile`: `ENV NEWSPHOTOSTALKER_DOCKER=1`.
3. `reuters_login.py`:
   - `en_docker() -> bool`: `os.environ.get("NEWSPHOTOSTALKER_DOCKER") == "1"`.
   - `instrucciones_login() -> str`: en Docker, «Rehazla por noVNC: en el servidor, desde la carpeta del programa, `sh deploy/docker/login_novnc.sh`; abre la dirección que imprime, entra en Reuters y pulsa Intro en esa terminal.»; fuera, el texto de hoy («Entra a mano una vez desde «ajustes → iniciar sesión en Reuters» (login_reuters.bat / python -m scripts.login_reuters): se abre una ventana del navegador, resuelves el acceso y la sesión queda guardada en el perfil.»).
   - `start_login()` NO cambia (la imagen noVNC lo usa vía `scripts.login_reuters`; esa imagen hereda la variable, así que la comprobación de Docker no va en `start_login`).
4. Los tres textos que hoy dicen «Entra a mano … ajustes → iniciar sesión en Reuters …»
   (dos `SinSesionError` en `reuters.py`, aviso de sesión caída en `keepalive.py`) usan
   `instrucciones_login()`; conservan la duración y la frase de que el login no se automatiza.
5. Panel: `main.py` pasa `en_docker=en_docker()` a `settings.html`. En Docker, en lugar
   del formulario del botón, un párrafo `muted small`: «En Docker el botón no sirve: no hay
   pantalla. Desde el servidor, en la carpeta del programa:» + `<code>sh deploy/docker/login_novnc.sh</code>`
   + «Abre la dirección que imprime (puerto 6080), entra en Reuters y pulsa Intro en esa terminal. El servicio se para mientras tanto y vuelve solo.» El resto de la página igual.

## Aceptación
1. `instrucciones_login()` con y sin la variable (monkeypatch del entorno).
2. `/settings` en Docker no tiene el formulario `/reuters/login` y sí la orden; fuera de Docker, al revés.
3. SinSesionError y aviso del keep-alive llevan las instrucciones de Docker cuando toca.
4. `sh -n deploy/docker/login_novnc.sh` sin errores.
