<p align="right"><b>English</b> · <a href="README.es.md">Español</a></p>

# newsphotostalker

Monitor for press agency photographers. AP, Reuters, AFP, Getty.
Version 1.3.0. MIT licence. Windows, macOS, Linux.

[Releases](../../releases) · [Manual (Spanish)](MANUAL.md)

<p align="center">
  <img src="docs/screenshots/01-dashboard.png" alt="Panel" width="860">
</p>

## Purpose

Periodic search of the four agencies by photographer or text query.
New images are downloaded and stored locally with caption, byline, credit and
date. One panel for all agencies. Single user. Web interface on the local
machine.

## Functions

- Search by photographer or by text, per agency.
- Global refresh on a schedule (minimum interval: 24 h) or on demand.
  Random advance of up to `refresh_jitter_minutes` (default 20).
- New-image flag per search. Cleared on opening that search only.
- Per-search results calendar: days of the month with photos, and how many.
- Groups. Drag-and-drop ordering. Group feed: all images of the group's
  searches, newest first.
- Backfill: retrieval of older images up to the retention limit.
- Retention per search: by age (months) or by size (MB). Automatic purge.
- Backoff on HTTP 429/403: agency paused 30 min to 24 h, step per block,
  reset on success. If an agency is backed off, its failed searches are retried
  automatically when the backoff ends (up to 3 times, never later than the next
  refresh).
- Optional user fetch module for Getty/AFP.
- Getty/AFP share a cap of `getty_fichas_por_hora` large photo detail pages per
  hour (default 20; 0 = always keep the 612 px comp).
- Webhook alerts, edge-triggered.
- Chrome User-Agent kept current (Google version API, weekly cache).

## Agencies

| Agency  | Account  | Method                              | Stored size |
|---------|----------|-------------------------------------|-------------|
| AP      | none     | public search API                   | 1024 px     |
| Getty   | none     | server-rendered pages, gettyimages.es | 2048 px   |
| AFP     | none     | via Getty                           | 2048 px     |
| Reuters | required | headless browser, user session      | 640 px      |

Sizes are the largest unlicensed previews each service delivers. Watermarked.
Licensing is the user's matter.

Getty: queried at gettyimages.es. gettyimages.com returns 403 to the
application since 30-10-2026. Photographer name must be exact and complete.

<p align="center">
  <img src="docs/screenshots/02-reuters.png" alt="Reuters search" width="860">
</p>

<p align="center">
  <img src="docs/screenshots/03-getty.png" alt="Getty search" width="860">
</p>

## Installation

Download the package for the system from [releases](../../releases). Unpack.
Python, Playwright and dependencies are included.

| System  | Launch                       |
|---------|------------------------------|
| Windows | `newsphotostalker.bat`       |
| macOS   | `newsphotostalker.app`       |
| Linux   | `./newsphotostalker`         |

Linux, installation script:

```sh
curl -fsSL https://raw.githubusercontent.com/jaimealekos/newsphotostalker/main/install.sh | sh
```

The program runs from a tray icon (macOS: menu bar). The panel opens in the
default browser. Initial credentials: `admin` / `admin`. Change under
`ajustes → tu cuenta`. A password change closes all sessions of the user.

Data directory: `data/`, beside the launcher. Contains database, images,
browser profile, key and log. Backup of `data/` is a full backup. The
directory must be writable: do not unpack into `C:\Program Files`.

Log: `data/newsphotostalker.log`. Rotation at 10 MB, 5 files kept. Also under
Docker. Windows: `newsphotostalker (consola).bat` runs with a visible console.

Panel language: Spanish.

### macOS

Unsigned application. On first launch: cancel the warning, then
System Settings → Privacy & Security → Open Anyway. Alternative, from the
program directory:

```sh
xattr -dr com.apple.quarantine . && ./newsphotostalker
```

### Server

```sh
newsphotostalker --host 0.0.0.0 --sin-navegador
```

Docker: `docker-compose.yml` in the repository root.

## Reuters session

Manual sign-in, once: `ajustes → iniciar sesión en Reuters`. A browser window
opens. On close, the session is verified and stored in `data/browser/`.
Searches run headless thereafter.

- Keep-alive: minimal search every `reuters_keepalive_minutes` (default 60).
- Session loss: confirmed on two consecutive keep-alive passes, then alert.
- Automatic sign-in (`reuters_autologin: true`, off by default): one attempt
  per confirmed loss, at most one per 24 h. Not attempted with a CAPTCHA
  visible. Disabled after a failure until a manual sign-in.
- Assisted sign-in (Docker): alert carries a link to `/reuters/asistido`.
  User solves the CAPTCHA in noVNC; the program enters the credentials.
  It opens Chrome without Playwright (over CDP), because DataDome blocks
  Playwright-launched Chrome at sign-in.
- Server without display: `sh deploy/docker/login_novnc.sh`, or export the
  session on another machine (`exportar sesión`) and import it
  (`importar sesión`).
- IP block by DataDome (whole page replaced; a DataDome frame over the login
  form is a dropped session, not a block): Reuters untouched for `reuters_bloqueo_pausa_horas`
  (default 24). One alert. Automatic resumption.

Browser: installed Chrome, Edge, Brave or Chromium. Bundled on macOS and Linux.

## Build from source

Python 3.12.

```sh
git clone https://github.com/jaimealekos/newsphotostalker.git
cd newsphotostalker
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m playwright install chromium
cp config.example.yaml config.local.yaml
.venv/bin/python run.py
```

Tests: `python -m pytest -q`.
Packages: built and checked by [GitHub Actions](.github/workflows/release.yml)
on each `v*` tag.

Components: FastAPI, SQLAlchemy/SQLite, APScheduler, Playwright (Reuters only).
No telemetry. Network traffic limited to the four agencies and, if
configured, the alert webhook.

## Licence

[MIT](LICENSE).

newsphotostalker is not affiliated with AP, Reuters, AFP or Getty Images.
Photographs belong to their authors and agencies.
