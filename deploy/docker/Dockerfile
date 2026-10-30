# Imagen Docker de newsphotostalker para un servidor.
# Base de Playwright (trae Xvfb y las dependencias del navegador) + Google Chrome
# real (mejor huella para Reuters/DataDome que el Chromium de Playwright).
#
# Construir desde la RAÍZ del repo:
#   docker build -t newsphotostalker -f deploy/docker/Dockerfile .
# O con docker compose (ver docker-compose.yml en la raíz).
FROM mcr.microsoft.com/playwright/python:v1.49.1-noble

# Google Chrome estable (para Reuters). En config.local.yaml pon:
#   playwright.executable_path: /usr/bin/google-chrome
RUN apt-get update \
 && apt-get install -y --no-install-recommends wget gnupg ca-certificates \
 && wget -qO- https://dl.google.com/linux/linux_signing_key.pub \
      | gpg --dearmor -o /usr/share/keyrings/google.gpg \
 && echo "deb [arch=amd64 signed-by=/usr/share/keyrings/google.gpg] http://dl.google.com/linux/chrome/deb/ stable main" \
      > /etc/apt/sources.list.d/google-chrome.list \
 && apt-get update && apt-get install -y --no-install-recommends google-chrome-stable \
 && rm -rf /var/lib/apt/lists/*

# Marca de que corremos en un contenedor: sin pantalla, el panel cambia el botón
# del login de Reuters por la orden de noVNC (ver app/ingest/reuters_login.py).
# La imagen noVNC hereda esta variable, así que su login sigue funcionando.
ENV NEWSPHOTOSTALKER_DOCKER=1

WORKDIR /srv/app
COPY requirements.txt .
RUN pip install --no-cache-dir --break-system-packages -r requirements.txt \
 || pip install --no-cache-dir -r requirements.txt

# Login asistido de Reuters (app/ingest/reuters_asistido.py): x11vnc y websockify
# los lanza el flujo cuando hace falta; openbox lo arranca with-xvfb.sh.
# Va DESPUÉS de pip: websockify trae python3-typing-extensions de apt, y pip no
# puede sustituir un paquete de apt («uninstall-no-record-file»). Así cada uno
# vive en su carpeta y lo de pip va antes en sys.path.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      x11vnc novnc websockify openbox x11-utils \
 && rm -rf /var/lib/apt/lists/*
COPY . .

EXPOSE 8000 6080
# Reuters corre HEADED: with-xvfb.sh lanza Xvfb y ejecuta uvicorn bajo ese display.
# Correr el contenedor con --init (docker run --init / init: true en compose).
CMD ["sh","deploy/docker/with-xvfb.sh","uvicorn","app.main:app","--host","0.0.0.0","--port","8000"]
