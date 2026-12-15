<p align="right"><a href="README.md">English</a> · <b>Español</b></p>

# newsphotostalker

Vigilancia de fotógrafos de agencia. AP, Reuters, AFP, Getty.
Versión 1.3.0. Licencia MIT. Windows, macOS, Linux.

[Descargas](../../releases) · [Manual](MANUAL.md)

<p align="center">
  <img src="docs/screenshots/01-dashboard.png" alt="Panel" width="860">
</p>

## Objeto

Búsqueda periódica en las cuatro agencias por fotógrafo o por texto. Las
imágenes nuevas se descargan y se guardan en local con pie, autor, crédito y
fecha. Un panel para todas las agencias. Un usuario. Interfaz web en la
máquina local.

## Funciones

- Búsqueda por fotógrafo o por texto, por agencia.
- Refresco global programado (intervalo mínimo: 24 h) o a petición. Adelanto
  aleatorio de hasta `refresh_jitter_minutes` (20 por defecto).
- Marca de novedades por búsqueda. Se apaga solo al abrir esa búsqueda.
- Calendario de resultados por búsqueda: días del mes con fotos y su recuento.
- Grupos. Orden por arrastre. Feed de grupo: todas las imágenes de sus
  búsquedas, de la más nueva a la más antigua.
- Relleno de histórico hasta el límite de retención.
- Retención por búsqueda: por antigüedad (meses) o por espacio (MB). Purga
  automática.
- Retroceso ante HTTP 429/403: agencia en pausa de 30 min a 24 h, un escalón
  por bloqueo, vuelta a cero al primer éxito. Si una agencia queda en retroceso,
  sus búsquedas fallidas se reintentan solas al acabar el retroceso (hasta 3
  veces, nunca más tarde del siguiente refresco).
- Módulo de descarga propio opcional para Getty/AFP.
- Getty y AFP comparten un tope de `getty_fichas_por_hora` fichas grandes por
  hora (20 por defecto; 0 = todo a 612).
- Avisos por webhook, por flanco.
- User-Agent de Chrome al día (API de versiones de Google, caché semanal).

## Agencias

| Agencia | Cuenta    | Método                                    | Tamaño guardado |
|---------|-----------|-------------------------------------------|-----------------|
| AP      | no        | API pública de búsqueda                   | 1024 px         |
| Getty   | no        | páginas servidas, gettyimages.es          | 2048 px         |
| AFP     | no        | vía Getty                                 | 2048 px         |
| Reuters | necesaria | navegador headless, sesión del usuario    | 640 px          |

Tamaños: la mayor previsualización sin licencia que da cada servicio. Con marca
de agua. La licencia es asunto del usuario.

Getty: consulta en gettyimages.es. gettyimages.com responde 403 a la aplicación
desde el 30-10-2026. Nombre de fotógrafo exacto y completo.

<p align="center">
  <img src="docs/screenshots/02-reuters.png" alt="Búsqueda de Reuters" width="860">
</p>

<p align="center">
  <img src="docs/screenshots/03-getty.png" alt="Búsqueda de Getty" width="860">
</p>

## Instalación

Paquete del sistema en [descargas](../../releases). Descomprimir. Python,
Playwright y dependencias incluidos.

| Sistema | Arranque                 |
|---------|--------------------------|
| Windows | `newsphotostalker.bat`   |
| macOS   | `newsphotostalker.app`   |
| Linux   | `./newsphotostalker`     |

Linux, guion de instalación:

```sh
curl -fsSL https://raw.githubusercontent.com/jaimealekos/newsphotostalker/main/install.sh | sh
```

El programa reside en un icono junto al reloj (macOS: barra de menús). El panel
se abre en el navegador. Credenciales iniciales: `admin` / `admin`. Cambio en
`ajustes → tu cuenta`. Un cambio de contraseña cierra todas las sesiones del
usuario.

Directorio de datos: `data/`, junto al lanzador. Contiene base, imágenes,
perfil de navegador, clave y registro. Copia de `data/` = copia completa.
Requiere permiso de escritura: no descomprimir en `C:\Archivos de programa`.

Registro: `data/newsphotostalker.log`. Rota a 10 MB, guarda 5. También bajo
Docker. Windows: `newsphotostalker (consola).bat` arranca con consola visible.

### macOS

Aplicación sin firmar. Primer arranque: cancelar el aviso; Ajustes del Sistema
→ Privacidad y seguridad → Abrir igualmente. Alternativa, desde la carpeta del
programa:

```sh
xattr -dr com.apple.quarantine . && ./newsphotostalker
```

### Servidor

```sh
newsphotostalker --host 0.0.0.0 --sin-navegador
```

Docker: `docker-compose.yml` en la raíz del repositorio.

## Sesión de Reuters

Entrada manual, una vez: `ajustes → iniciar sesión en Reuters`. Se abre una
ventana de navegador. Al cerrarla, la sesión se comprueba y se guarda en
`data/browser/`. Las búsquedas siguientes van sin ventana.

- Keep-alive: búsqueda mínima cada `reuters_keepalive_minutes` (60 por defecto).
- Caída de sesión: confirmada en dos pasadas seguidas del keep-alive; después,
  aviso.
- Login automático (`reuters_autologin: true`, desactivado por defecto): un
  intento por caída confirmada, como máximo uno cada 24 h. Nunca con CAPTCHA a
  la vista. Bloqueado tras un fallo hasta una entrada manual.
- Login asistido (Docker): el aviso lleva enlace a `/reuters/asistido`. El
  usuario resuelve el CAPTCHA en noVNC; el programa teclea las credenciales.
  Abre Chrome sin Playwright (conectado por CDP), porque DataDome bloquea en
  el login al Chrome lanzado por Playwright.
- Servidor sin pantalla: `sh deploy/docker/login_novnc.sh`, o exportar la
  sesión en otra máquina (`exportar sesión`) e importarla (`importar sesión`).
- Bloqueo de IP por DataDome (la página entera es el muro; un marco de
  DataDome sobre el login es sesión caída, no bloqueo): Reuters sin tocar durante
  `reuters_bloqueo_pausa_horas` (24 por defecto). Un aviso. Reanudación
  automática.

Navegador: Chrome, Edge, Brave o Chromium instalado. Incluido en macOS y Linux.

## Desde el código

Python 3.12.

```sh
git clone https://github.com/jaimealekos/newsphotostalker.git
cd newsphotostalker
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m playwright install chromium
cp config.example.yaml config.local.yaml
.venv/bin/python run.py
```

Pruebas: `python -m pytest -q`.
Paquetes: los construye y comprueba [GitHub Actions](.github/workflows/release.yml)
en cada etiqueta `v*`.

Componentes: FastAPI, SQLAlchemy/SQLite, APScheduler, Playwright (solo
Reuters). Sin telemetría. Tráfico de red limitado a las cuatro agencias y, si
se configura, al webhook de avisos.

## Licencia

[MIT](LICENSE).

newsphotostalker no está afiliado a AP, Reuters, AFP ni Getty Images.
Las fotografías pertenecen a sus autores y agencias.
