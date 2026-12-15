# Despliegue

Tres formas de correr newsphotostalker.

## 1. Windows, a demanda

Doble clic en `arrancar_servidor.bat` (en la raíz). Arranca el servidor, abre el
navegador y deja la ventana abierta. Es la forma más simple si solo consultas de
vez en cuando; además el login de Reuters se hace en una ventana de Chrome normal.

## 2. Docker (servidor 24/7)

Desde la raíz del repo:

```bash
cp config.example.yaml config.local.yaml    # mode: live, credenciales,
                                             # playwright.executable_path: /usr/bin/google-chrome
docker compose up -d --build                 # panel en http://SERVIDOR:8000
```

La imagen incluye **Google Chrome** y lanza el navegador bajo **Xvfb** (Reuters
corre headed). `data/` y `config.local.yaml` se montan como volúmenes.

### Login de Reuters en un servidor sin pantalla

El login de Reuters necesita interacción humana una vez. En un servidor sin
pantalla —y dentro de Docker no hay ninguna— se hace por **noVNC**: un escritorio
virtual con el navegador dentro, publicado en el navegador de tu equipo.

Desde la raíz del repo:

```bash
sh deploy/docker/login_novnc.sh
```

El script pone al día la imagen base, construye la de noVNC, **para el servicio**
(una sola instancia de navegador sobre el perfil a la vez) e imprime una dirección
`http://SERVIDOR:6080/vnc.html`. Ábrela y entra en Reuters en la ventana que
verás ahí —correo, contraseña y el deslizador de DataDome si aparece— **hasta ver
tu panel**, no a medias; luego pulsa **Intro** en esa terminal. Ahí se comprueba
de verdad si la sesión quedó —te lo dice, no lo da por hecho— y **el servicio
vuelve solo**, también con error o Ctrl+C. Necesita `config.local.yaml` en la
raíz; si falta, lo dice y no arranca.

La sesión queda en `data/browser/` (volumen compartido) y la app la reutiliza.
Al terminar, el contenedor se para solo.

Verás un aviso de Chrome sobre `--no-sandbox` y errores de `dbus` en la
consola: son normales dentro de un contenedor y no afectan al login.

<details>
<summary>Alternativa: construirlo y lanzarlo a mano</summary>

```bash
docker build -t newsphotostalker     -f deploy/docker/Dockerfile .
docker build -t newsphotostalker-vnc -f deploy/docker/Dockerfile.vnc deploy/docker
docker compose stop
docker run --rm -it --init --shm-size=1g -p 6080:6080 \
  -v "$PWD/data":/srv/app/data \
  -v "$PWD/config.local.yaml":/srv/app/config.local.yaml:ro \
  newsphotostalker-vnc
docker compose start
```

Las dos opciones raras del `docker run` no son adorno:

- **`-it`** — el Intro tiene que llegar a algún sitio. Sin esto la entrada está
  cerrada, el programa lee fin-de-fichero, da el Intro por pulsado al instante y
  termina con «no se detectó la sesión» antes de que te dé tiempo a abrir el
  navegador.
- **`--shm-size=1g`** — Docker da 64 MB a `/dev/shm` y el renderizador de Chrome
  se ahoga ahí: la ventana abre, la pestaña dice «Login | Reuters Connect»… y la
  página es un «Aw, Snap!» (SIGTRAP). Las búsquedas no lo sufren porque
  Playwright pasa `--disable-dev-shm-usage` por su cuenta; el login abre el
  navegador del sistema a pelo y no.

</details>

### Si la pantalla de noVNC sale negra

Con el contenedor en marcha, desde otra terminal:

```bash
docker exec <contenedor> sh -c 'DISPLAY=:99 xwininfo -root -children'
```

Si no aparece ninguna ventana grande, el navegador no llegó a arrancar. Si
aparece, arrancó y el problema está en lo que pinta — y entonces lo más probable
es esto:

> **Chrome 151 falla al pintar bajo Xvfb.** Medido A/B en el mismo servidor, con
> el mismo flujo y las mismas opciones, cambiando solo el navegador: con Chrome
> **150.0.7871.181** el login se ve; con **151.0.7922.75** la ventana existe pero
> se queda negra. Chrome intenta Vulkan por ZINK, falla
> (`VK_ERROR_INCOMPATIBLE_DRIVER`) y no llega a componer nada. La imagen ya
> arranca con `--disable-features=Vulkan`, que lo evita casi siempre, pero **no
> del todo**: en pruebas repetidas hubo tandas enteras en negro y, minutos
> después, la misma imagen funcionando. No está resuelto de raíz.
>
> Si te toca: para el contenedor y vuelve a lanzarlo, que suele bastar. Si
> insiste, usa la alternativa de aquí abajo, que no depende de nada de esto.
>
> Las **búsquedas no sufren este problema**: las lanza Playwright con sus propias
> opciones (verificado con Chrome 151). Es exclusivo del login, que abre el
> navegador del sistema tal cual.

**Alternativa sin noVNC:** haz el login en tu portátil, exporta la sesión
(*ajustes → exportar sesión*) e impórtala en el servidor (*ajustes → importar
sesión*). Viaja un JSON con las cookies ya descifradas, así que cruza entre
sistemas. No te ahorra el login, lo mueve a donde hay pantalla.

### Zona horaria

La hora del refresco diario y las de los avisos son las del contenedor, UTC por
defecto. Para otra, `TZ` en el entorno del compose, p. ej. en un
`docker-compose.override.yml` junto al principal:

```yaml
services:
  newsphotostalker:
    environment:
      TZ: Europe/Madrid
```

### Túnel opcional para comprobaciones cruzadas

Servicio `tunnel` del compose: SOCKS5 en `127.0.0.1:1081` del servidor, que sale
por otra máquina vía `ssh -D`. Sirve para mirar una web desde otra IP (p. ej.
si un bloqueo de Reuters es de la IP del servidor o general). La app no sale
por él.

1. En el servidor, `./tunnel/id_ed25519` (clave dedicada, sin frase) y
   `./tunnel/known_hosts` con la huella del otro extremo; la pública, en su
   `authorized_keys`.
2. `./tunnel/tunnel.env` con `TUNNEL_HOST=usuario@host` y
   `TUNNEL_PORT=<puerto ssh>`.
3. `docker compose --profile tunnel up -d --build`. Prueba:
   `curl --socks5-hostname 127.0.0.1:1081 https://ifconfig.me`.

## 3. systemd + nginx (sin Docker)

Plantillas en este directorio:

- `newsphotostalker.service` — servicio systemd (el motor escucha en un socket
  unix; ajusta usuario y rutas).
- `nginx.conf.example` — nginx como único expuesto: sirve `/static` y `/media`
  desde disco y pasa lo dinámico al socket.

Reuters headed necesita display: arranca bajo `xvfb-run` (ver comentario en el
`.service`) y haz el primer login con `python -m scripts.login_reuters`.

## Fichero `docker/with-xvfb.sh`

Arranca Xvfb de forma robusta (limpia locks de X huérfanos que, tras un
`docker restart`, impedirían que Xvfb rearranque) y ejecuta el comando principal.
