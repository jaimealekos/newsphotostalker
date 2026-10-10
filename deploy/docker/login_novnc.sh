#!/bin/sh
# Login de Reuters por noVNC, en un paso, desde la carpeta del proyecto:
#
#   sh deploy/docker/login_novnc.sh
#
# Construye la imagen con escritorio virtual, para el servicio normal (una sola
# instancia de navegador sobre el perfil a la vez), levanta el login dentro y,
# al salir —también con error o Ctrl+C—, vuelve a arrancar el servicio.
#
# Abre en tu navegador la dirección que imprime, entra en Reuters hasta ver tu
# panel y pulsa Intro en ESTA terminal: la sesión queda guardada en el perfil.
set -eu

# La carpeta del proyecto: el script vive en deploy/docker/, así que la raíz es
# el padre de deploy/. Se entra ahí para que el contexto de docker y los
# volúmenes relativos apunten al repo aunque se lance desde otro sitio.
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
proyecto=$(CDPATH= cd -- "$script_dir/../.." && pwd)
cd "$proyecto"

# El puerto donde se publica el escritorio virtual: el mismo en el anfitrión y
# en la dirección que se imprime.
PUERTO=6080

# El contenedor monta config.local.yaml: sin él no hay nada que montar, así que
# se dice cómo crear el fichero en vez de dejar que docker falle con un «bind
# mount» críptico.
if [ ! -f config.local.yaml ]; then
  echo "falta config.local.yaml: cópialo de config.example.yaml y ajusta mode: live," >&2
  echo "las credenciales y playwright.executable_path: /usr/bin/google-chrome." >&2
  exit 1
fi

# 1. La imagen noVNC se construye SOBRE la normal, así que primero se pone al
#    día la base (newsphotostalker:latest) y luego la de noVNC (Xvfb + x11vnc +
#    noVNC).
echo "construyendo la imagen base…"
docker compose build
echo "construyendo la imagen noVNC…"
docker build -t newsphotostalker-vnc -f deploy/docker/Dockerfile.vnc deploy/docker

# 2. Una sola instancia de navegador puede usar el perfil: se para el servicio
#    mientras dure el login.
echo "parando el servicio…"
docker compose stop

# 3. Al salir, se vuelve a levantar solo. Ctrl+C y TERM se traducen a un exit
#    para que el trap de salida corra una sola vez y deje el servicio arriba.
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'echo "levantando el servicio otra vez…"; docker compose start' EXIT

echo
echo "Abre en tu navegador:  http://$(hostname):$PUERTO/vnc.html"
echo "Entra en Reuters hasta ver tu panel y pulsa Intro en ESTA terminal."
echo

# 4. El login, interactivo. -it para que el Intro llegue; --shm-size para que
#    Chrome no se ahogue; el perfil y la config del proyecto, montados dentro.
#    El código de salida es el del contenedor.
docker run --rm -it --init --shm-size=1g -p "$PUERTO":6080 \
  -v "$PWD/data":/srv/app/data \
  -v "$PWD/config.local.yaml":/srv/app/config.local.yaml:ro \
  newsphotostalker-vnc
