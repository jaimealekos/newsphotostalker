"""FastAPI application: newsphotostalker 1.1 — panel + API, un solo usuario.

En producción no se expone directamente: corre detrás de nginx en un socket
unix (ver ``deploy/``). nginx sirve ``/static`` y ``/media`` como ficheros y
solo lo dinámico llega aquí.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from urllib.parse import quote

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from . import auth, enlaces, registro, scheduler, services
from .config import BUNDLE_DIR, get_settings
from .database import get_db, init_db
from .models import Asset, Search, User

# El registro, aquí y no solo en run.py: un despliegue con Docker arranca
# `uvicorn app.main:app` directamente, sin pasar por run.py, y uvicorn configura
# únicamente sus propios loggers. Sin esto se perderían los mensajes
# informativos («keepalive: sesión Reuters viva») y el fichero de data/, el único
# que sobrevive a recrear el contenedor. Ver app/registro.py.
registro.monta_registro(get_settings().data_dir)

templates = Jinja2Templates(directory=str(BUNDLE_DIR / "app" / "templates"))
# Disponible en todas las plantillas: la búsqueda de un fotógrafo en la web de
# su agencia (ver app/enlaces.py). Como global y no como variable de contexto
# para no tener que acordarse de pasarla en cada ruta que pinte fotos.
templates.env.globals["url_del_fotografo"] = enlaces.url_del_fotografo


def _static_version(name: str) -> str:
    """Sello de versión de un estático: su fecha de modificación.

    Va en la URL (`?v=`), que es lo único que obliga a un navegador que ya tiene
    el CSS o el JS viejos en caché a pedir los nuevos: la página se pide siempre
    al servidor, pero un `/static/app.js` sin sello lo puede servir de su caché
    sin preguntar. Con un despliegue, cambia el sello y cambia la URL.
    """
    try:
        return str(int((BUNDLE_DIR / "app" / "static" / name).stat().st_mtime))
    except OSError:
        return "0"


templates.env.globals["static_version"] = _static_version


class _EstaticosSinCache(StaticFiles):
    """Estáticos que el navegador no puede dar por buenos a su gusto.

    Sin `Cache-Control`, los navegadores se inventan una caducidad (un 10 % de
    la antigüedad del fichero) y tras un despliegue siguen enseñando el panel
    con el CSS y el JS de ayer: el botón nuevo sale sin estilo y sin su
    comportamiento. Se obliga a revalidar; el ETag hace que lo normal sea un
    304 barato.
    """

    async def get_response(self, path, scope):
        respuesta = await super().get_response(path, scope)
        if respuesta.status_code == 200:
            respuesta.headers["cache-control"] = "no-cache"
        return respuesta


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    scheduler.start()
    yield
    scheduler.shutdown()


app = FastAPI(title="newsphotostalker", lifespan=lifespan)

settings = get_settings()
app.mount(
    "/static",
    _EstaticosSinCache(directory=str(BUNDLE_DIR / "app" / "static")),
    name="static",
)
app.mount("/media", StaticFiles(directory=str(settings.media_dir)), name="media")


# --- autenticación ---------------------------------------------------------
class NotAuthenticated(Exception):
    """Sin sesión válida → a /login."""


@app.exception_handler(NotAuthenticated)
async def _to_login(request: Request, exc: NotAuthenticated):
    return RedirectResponse("/login", status_code=303)


def current_user(request: Request, db: Session) -> User | None:
    token = request.cookies.get(auth.COOKIE_NAME)
    uid = auth.token_user_id(token) if token else None
    user = db.get(User, uid) if uid else None
    # La firma va ligada a la contraseña: tras cambiarla, la cookie no vale.
    if user is None or auth.verify_token(token, user.password_hash) != user.id:
        return None
    return user


def require_user(request: Request, db: Session = Depends(get_db)) -> User:
    user = current_user(request, db)
    if user is None:
        raise NotAuthenticated()
    return user


def _own_search(db: Session, search_id: int, user: User) -> Search | None:
    search = db.get(Search, search_id)
    if search is None or search.user_id != user.id:
        return None
    return search


# --- template helpers -----------------------------------------------------
def _humanize_dt(value: datetime | None) -> str:
    if value is None:
        return "—"
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    delta = datetime.now(timezone.utc) - value
    secs = int(delta.total_seconds())
    if secs < 60:
        return "hace un momento"
    if secs < 3600:
        return f"hace {secs // 60} min"
    if secs < 86400:
        return f"hace {secs // 3600} h"
    return value.strftime("%Y-%m-%d %H:%M")


_MESES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]
_DIAS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]


def _dateline() -> str:
    """Fecha de la cabecera, al estilo del encabezado de un despacho."""
    hoy = datetime.now()
    return f"{_DIAS[hoy.weekday()]} {hoy.day} {_MESES[hoy.month - 1]} {hoy.year}"


def _short_dt(value: datetime | None) -> str:
    """Fecha corta en castellano: «2 ago, 14:35» (con el año si no es de este)."""
    if value is None:
        return "—"
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    stamp = f"{value.day} {_MESES[value.month - 1]}"
    if value.year != datetime.now(timezone.utc).year:
        return f"{stamp} {value.year}"
    return f"{stamp}, {value:%H:%M}"


templates.env.filters["humanize"] = _humanize_dt
templates.env.filters["corta"] = _short_dt
templates.env.filters["ymd"] = lambda v: v.strftime("%Y-%m-%d") if v else "—"
templates.env.globals["settings"] = settings


def _ctx(request: Request, **kwargs) -> dict:
    base = {
        "request": request,
        "agency_choices": services.AGENCY_CHOICES,
        "kind_choices": services.KIND_CHOICES,
        "retention_choices": services.RETENTION_CHOICES,
        "hoy": _dateline(),
        "user": None,
    }
    base.update(kwargs)
    return base


# --- login / logout --------------------------------------------------------
@app.get("/login", response_class=HTMLResponse)
def login_form(
    request: Request, db: Session = Depends(get_db), error: int = 0, cambiada: int = 0
):
    if current_user(request, db):
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(
        "login.html", _ctx(request, error=error, cambiada=cambiada)
    )


@app.post("/login")
def login(
    db: Session = Depends(get_db),
    username: str = Form(""),
    password: str = Form(""),
    remember: str = Form("off"),
):
    from sqlalchemy import select

    user = db.scalar(select(User).where(User.username == username.strip()))
    if not user or not auth.verify_password(password, user.password_hash):
        return RedirectResponse("/login?error=1", status_code=303)

    remember_me = str(remember).lower() in ("1", "true", "on", "yes")
    seconds = (auth.REMEMBER_DAYS * 86400) if remember_me else (auth.SESSION_HOURS * 3600)
    token = auth.make_token(user.id, user.password_hash, seconds=seconds)
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(
        auth.COOKIE_NAME,
        token,
        # Sin "recordar": cookie de sesión (muere al cerrar el navegador).
        max_age=seconds if remember_me else None,
        httponly=True,
        samesite="lax",
    )
    return response


@app.post("/logout")
def logout():
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(auth.COOKIE_NAME)
    return response


# --- panel ------------------------------------------------------------------
# La luz de novedades es de cada búsqueda y vive en la base de datos
# (``Search.seen_at``), no en una cookie del navegador: abrir una búsqueda apaga
# solo la suya y el estado sobrevive a cambiar de navegador o borrar cookies.
@app.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
    edit: int | None = None,
    order: int = 0,
):
    return templates.TemplateResponse(
        "dashboard.html",
        _ctx(
            request,
            blocks=services.panel_blocks(db, user.id),
            all_groups=services.user_groups(db, user.id),
            edit_id=edit,
            order_mode=bool(order),
            user=user,
        ),
    )


@app.get("/searches/new", response_class=HTMLResponse)
def new_search_form(request: Request, user: User = Depends(require_user)):
    return templates.TemplateResponse(
        "search_form.html",
        _ctx(request, search=None, default_cadence=settings.default_cadence_minutes, user=user),
    )


@app.post("/searches")
def create_search(
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
    name: str = Form(""),
    agency: str = Form(...),
    kind: str = Form(...),
    query: str = Form(...),
    cadence_minutes: int = Form(360),
    retention_mode: str = Form("time"),
    retention_months: str = Form(""),
    retention_mb: str = Form(""),
    enabled: str = Form("on"),
):
    services.create_search(db, locals_to_form(locals()), user.id, primera_carga=True)
    return RedirectResponse("/", status_code=303)


@app.get("/searches/{search_id}", response_class=HTMLResponse)
def search_view(
    search_id: int,
    request: Request,
    page: int = 1,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    search = _own_search(db, search_id, user)
    if not search:
        return RedirectResponse("/", status_code=303)

    # La frontera: dónde se quedó tu última visita. Se congela en una cookie DE
    # SESIÓN la primera vez que abres esta búsqueda con este navegador abierto,
    # justo antes de que `mark_seen` la mueva. De ahí salen las tres conductas:
    #   · recargar o pasar de página        -> la frontera no se mueve, siguen destacadas
    #   · abrir una foto                    -> esa deja de estarlo (Asset.seen_at)
    #   · cerrar el navegador y volver      -> la cookie murió con él y la frontera
    #                                          pasa a ser el `seen_at` ya avanzado: limpio
    frontera, hay_que_guardar = _frontera_de_sesion(request, search)
    services.mark_seen(db, search)

    per_page = services.get_app_settings(db).photos_per_page
    assets, total = services.search_assets(db, search_id, page=page, per_page=per_page)
    respuesta = templates.TemplateResponse(
        "search_view.html",
        _ctx(
            request,
            search=search,
            stats=services.search_stats(db, search),
            assets=assets,
            total=total,
            page=page,
            per_page=per_page,
            destacadas=services.ids_destacables(assets, frontera),
            user=user,
        ),
    )
    if hay_que_guardar is not None:
        _guarda_fronteras(respuesta, hay_que_guardar)
    return respuesta


#: Cookie DE SESIÓN (sin caducidad: el navegador la borra al cerrarse) con la
#: frontera de cada búsqueda abierta. Que muera con el navegador no es un
#: descuido: es justo lo que pide la regla de "se desmarcan al cerrarlo".
COOKIE_FRONTERAS = "novedades"
#: Tope de búsquedas recordadas, para que la cookie no crezca sin fin. Se
#: descartan las más antiguas; volver a una descartada solo significa que sus
#: novedades ya no salen destacadas.
MAX_FRONTERAS = 40


def _frontera_de_sesion(request: Request, search: Search):
    """(frontera de esta búsqueda, mapa a guardar en la cookie o None).

    Si ya había frontera para esta búsqueda no se toca: mientras el navegador
    siga abierto, las mismas fotos siguen destacadas aunque recargues.
    """
    fronteras = _lee_fronteras(request)
    clave = str(search.id)
    if clave in fronteras:
        try:
            return datetime.fromisoformat(fronteras[clave]), None
        except (TypeError, ValueError):
            pass  # cookie manipulada o de otra versión: se rehace

    frontera = search.seen_at  # antes de que mark_seen la mueva
    fronteras[clave] = frontera.isoformat() if frontera else ""
    if len(fronteras) > MAX_FRONTERAS:
        fronteras = dict(list(fronteras.items())[-MAX_FRONTERAS:])
    return frontera, fronteras


def _lee_fronteras(request: Request) -> dict:
    try:
        datos = json.loads(request.cookies.get(COOKIE_FRONTERAS) or "{}")
        return datos if isinstance(datos, dict) else {}
    except ValueError:
        return {}


def _guarda_fronteras(respuesta, fronteras: dict) -> None:
    respuesta.set_cookie(
        COOKIE_FRONTERAS,
        json.dumps(fronteras, separators=(",", ":")),
        httponly=True,
        samesite="lax",
        path="/",
        # Sin max_age ni expires A PROPÓSITO: así muere al cerrar el navegador.
    )


@app.post("/searches/{search_id}")
def update_search(
    search_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
    name: str = Form(""),
    agency: str = Form(...),
    kind: str = Form(...),
    query: str = Form(...),
    cadence_minutes: int = Form(360),
    retention_mode: str = Form("time"),
    retention_months: str = Form(""),
    retention_mb: str = Form(""),
    enabled: str = Form("off"),
    group_id: str = Form(""),
):
    search = _own_search(db, search_id, user)
    if search:
        # El grupo solo se acepta si es del usuario: el desplegable lo trae de su
        # propio panel, pero un POST a mano podría mandar el de cualquiera.
        if group_id and not services.own_group(db, int(group_id), user.id):
            group_id = ""
        services.update_search(db, search, locals_to_form(locals()))
    return RedirectResponse("/", status_code=303)


@app.post("/searches/{search_id}/delete")
def delete_search(
    search_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)
):
    search = _own_search(db, search_id, user)
    if search:
        services.delete_search(db, search)
    return RedirectResponse("/", status_code=303)


@app.post("/searches/{search_id}/toggle")
def toggle_search(
    search_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)
):
    search = _own_search(db, search_id, user)
    if search:
        services.toggle_search(db, search)
    return RedirectResponse("/", status_code=303)


@app.post("/searches/{search_id}/run")
def run_search_now(
    search_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)
):
    if _own_search(db, search_id, user):
        scheduler.run_now(search_id)
    return RedirectResponse("/", status_code=303)


@app.post("/searches/{search_id}/backfill")
def backfill_search_now(
    search_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)
):
    """Rellena el histórico de la búsqueda hasta su límite de retención (en 2º plano)."""
    if _own_search(db, search_id, user):
        scheduler.backfill_now(search_id)
    return RedirectResponse(f"/searches/{search_id}", status_code=303)


# El panel enseña en un calendario los días con fotos de cada búsqueda. Es de
# solo lectura: abrirlo no apaga la luz de novedades.
@app.get("/searches/{search_id}/calendar")
def search_calendar(
    search_id: int,
    year: str | None = None,
    month: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    search = _own_search(db, search_id, user)
    if not search:
        return JSONResponse({"error": "no existe"}, status_code=404)

    ahora = datetime.now(timezone.utc)
    # Se validan como texto para devolver 400 y no el 422 de FastAPI; el año
    # llega a 9999 porque las fechas se comparan como texto ISO de cuatro cifras.
    try:
        year = ahora.year if year in (None, "") else int(year)
        month = ahora.month if month in (None, "") else int(month)
    except (TypeError, ValueError):
        raise HTTPException(400, "mes o año inválido") from None
    if not (1 <= month <= 12) or not (1 <= year <= 9999):
        raise HTTPException(400, "mes o año inválido")

    dias = services.calendar_days(db, search, year, month)
    return JSONResponse(
        {
            "year": year,
            "month": month,
            "days": [{"day": dia, "count": dias[dia]} for dia in sorted(dias)],
        }
    )


# --- grupos y orden del panel ----------------------------------------------
@app.post("/panel/order")
async def save_panel_order(
    request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)
):
    """Guarda cómo quedó el panel: orden de los grupos, y qué búsqueda va en cuál."""
    payload = await request.json()
    items = payload.get("items") if isinstance(payload, dict) else payload
    moved = services.reorder_panel(db, user.id, items if isinstance(items, list) else [])
    return JSONResponse({"ok": True, "moved": moved})


@app.post("/groups")
def add_group(
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
    name: str = Form(""),
):
    services.create_group(db, user.id, name)
    return RedirectResponse("/?order=1", status_code=303)


@app.post("/groups/{group_id}")
def rename_group(
    group_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
    name: str = Form(""),
):
    grupo = services.own_group(db, group_id, user.id)
    if grupo:
        services.rename_group(db, grupo, name)
    return RedirectResponse("/?order=1", status_code=303)


@app.post("/groups/{group_id}/delete")
def remove_group(group_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)):
    """Quita el grupo. Sus búsquedas NO se borran: se mudan a «Sin grupo»."""
    grupo = services.own_group(db, group_id, user.id)
    if grupo:
        services.delete_group(db, grupo)
    return RedirectResponse("/?order=1", status_code=303)


@app.get("/groups/{group_id}", response_class=HTMLResponse)
def group_view(
    group_id: int,
    request: Request,
    page: int = 1,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    """El feed del grupo: las fotos de todas sus búsquedas, de nueva a vieja.

    A diferencia de entrar en una búsqueda, esto NO apaga ninguna luz de
    novedades: el feed es para leer el bloque de corrido, y dar por vistas de
    golpe todas las búsquedas del grupo borraría justo la información que el
    panel usa para decir dónde ha entrado algo.
    """
    grupo = services.own_group(db, group_id, user.id)
    if not grupo:
        return RedirectResponse("/", status_code=303)

    per_page = services.get_app_settings(db).photos_per_page
    assets, total = services.group_assets(db, group_id, page=page, per_page=per_page)
    return templates.TemplateResponse(
        "group_view.html",
        _ctx(
            request,
            grupo=grupo,
            busquedas=services.group_search_stats(db, group_id, user.id),
            assets=assets,
            total=total,
            page=page,
            per_page=per_page,
            destacadas=services.group_destacadas(db, assets, group_id),
            user=user,
        ),
    )


@app.get("/asset/{asset_id}", response_class=HTMLResponse)
def asset_detail(
    asset_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    asset = db.get(Asset, asset_id)
    if not asset or not _own_search(db, asset.search_id, user):
        return RedirectResponse("/", status_code=303)
    # Abrirla es verla: deja de salir destacada en la rejilla, para siempre.
    services.mark_asset_seen(db, asset)
    prev_id, next_id = services.adjacent_asset_ids(db, asset)
    return templates.TemplateResponse(
        "asset.html", _ctx(request, asset=asset, prev_id=prev_id, next_id=next_id, user=user)
    )


@app.get("/activity", response_class=HTMLResponse)
def activity(
    request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)
):
    runs = services.recent_runs(db, user.id, limit=100)
    search_names = {s.id: s.name for s in user.searches}
    return templates.TemplateResponse(
        "activity.html",
        _ctx(request, runs=runs, search_names=search_names, user=user),
    )


# --- ajustes ---------------------------------------------------------------
@app.get("/settings", response_class=HTMLResponse)
def settings_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
    sesion: str = "",
    aviso: str = "",
    clave: str = "",
):
    creds = {}
    for agency in ["ap", "reuters", "getty"]:
        c = settings.agencies.get(agency)
        creds[agency] = {
            "enabled": c.enabled if c else False,
            "has_login": c.has_login if c else False,
            "username": (c.username if c else None),
        }
    from .ingest.keepalive import hay_sesion_guardada
    from .ingest.live_base import browser_summary
    from .ingest.reuters_login import STATUS as reuters_login_status, en_docker

    return templates.TemplateResponse(
        "settings.html",
        _ctx(
            request,
            creds=creds,
            gstats=services.global_stats(db, user.id),
            app_settings=services.get_app_settings(db),
            # Solo dice si hay perfil de navegador guardado, no si la sesión
            # sigue siendo válida: eso únicamente se sabe ejecutando. Mismo
            # predicado que usa el keep-alive: antes se derivaba aquí la ruta a
            # mano (ignorando user_data_dir) y el panel podía decir «falta» con
            # una sesión perfectamente configurada en otra carpeta.
            reuters_profile=hay_sesion_guardada(settings),
            reuters_login=reuters_login_status,
            # Qué navegador conducirá Reuters ("" si no hay ninguno usable).
            browser_name=browser_summary(),
            # Dentro de un contenedor no hay pantalla: el panel cambia el botón
            # del login por la orden de noVNC.
            en_docker=en_docker(),
            # Resultado de exportar/importar la sesión, si se acaba de intentar.
            sesion_msg=sesion,
            # Motivo por el que se rechazaron los ajustes generales, si los hubo.
            aviso_msg=aviso,
            # Motivo por el que no se cambió la contraseña, si se intentó.
            clave_msg=clave,
            data_dir=str(settings.data_dir),
            user=user,
        ),
    )


@app.post("/settings/global")
def update_global_settings(
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
    photos_per_page: str = Form(""),
    refresh_every: str = Form(""),
    refresh_unit: str = Form("hours"),
    refresh_start_hour: str = Form(""),
    refresh_start_minute: str = Form("0"),
):
    try:
        services.update_app_settings(db, {
            "photos_per_page": photos_per_page,
            "refresh_every": refresh_every,
            "refresh_unit": refresh_unit,
            "refresh_start_hour": refresh_start_hour,
            "refresh_start_minute": refresh_start_minute,
        })
    except services.RefreshTooShortError as exc:
        db.rollback()
        return RedirectResponse(f"/settings?aviso={quote(str(exc))}", status_code=303)
    return RedirectResponse("/settings", status_code=303)


@app.post("/refresh-now")
def refresh_now_all(user: User = Depends(require_user)):
    scheduler.run_all_now()
    return RedirectResponse("/settings", status_code=303)


@app.get("/reuters/session/export")
def reuters_session_export(user: User = Depends(require_user)):
    """Descarga la sesión de Reuters para llevarla a otro equipo.

    Pensado para servidores sin pantalla: el login se hace donde hay monitor y
    aquí se recoge el resultado.
    """
    from .ingest import reuters_session
    from .ingest.live_base import BloqueoIpError

    try:
        estado = reuters_session.con_navegador_libre(reuters_session.export_state)
    except (reuters_session.SessionError, BloqueoIpError) as exc:
        return RedirectResponse(f"/settings?sesion={quote(str(exc))}", status_code=303)
    return Response(
        content=reuters_session.to_json(estado),
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="sesion-reuters.json"'},
    )


@app.post("/reuters/session/import")
def reuters_session_import(
    user: User = Depends(require_user), sesion: UploadFile = File(...)
):
    """Instala aquí una sesión exportada en otro equipo.

    Síncrona a propósito: por dentro conduce Playwright con su API de bloqueo,
    que estalla si se la llama desde el bucle de eventos. Declarada así, FastAPI
    la ejecuta en un hilo aparte y no hay conflicto.
    """
    from .ingest import reuters_session

    try:
        estado = reuters_session.from_json(sesion.file.read())
        mensaje = reuters_session.con_navegador_libre(reuters_session.import_state, estado)
    except reuters_session.SessionError as exc:
        mensaje = str(exc)
    except Exception as exc:  # noqa: BLE001 - subir un fichero no debe tumbar nada
        mensaje = f"{type(exc).__name__}: {exc}"
    return RedirectResponse(f"/settings?sesion={quote(mensaje)}", status_code=303)


@app.post("/reuters/login")
def reuters_login(user: User = Depends(require_user)):
    """Paso 1: abre el navegador normal en el login de Reuters (en 2º plano)."""
    scheduler.reuters_login_now("start")
    return RedirectResponse("/settings", status_code=303)


@app.post("/reuters/login/check")
def reuters_login_check(user: User = Depends(require_user)):
    """Paso 2: cierra el navegador del login y comprueba si la sesión quedó."""
    scheduler.reuters_login_now("check")
    return RedirectResponse("/settings", status_code=303)


@app.get("/reuters/asistido", response_class=HTMLResponse)
def reuters_asistido_page(request: Request, user: User = Depends(require_user)):
    """El enlace de los avisos: arranca el login asistido y enseña el botón de noVNC."""
    from .ingest import reuters_asistido

    host = request.url.hostname or "localhost"
    return templates.TemplateResponse(
        "reuters_asistido.html",
        _ctx(
            request,
            estado=reuters_asistido.estado(),
            enlace_novnc=reuters_asistido.enlace_novnc(settings, host),
            user=user,
        ),
    )


@app.post("/reuters/asistido")
def reuters_asistido_start(user: User = Depends(require_user)):
    """Arranca el flujo; si ya hay uno en marcha, devuelve el estado de ese."""
    from .ingest import reuters_asistido

    return JSONResponse(reuters_asistido.arranca(settings))


@app.get("/reuters/asistido/estado")
def reuters_asistido_estado(user: User = Depends(require_user)):
    from .ingest import reuters_asistido

    return JSONResponse(reuters_asistido.estado())


# --- la cuenta (una sola desde la 1.1) -------------------------------------
@app.post("/account")
def update_account(
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
    username: str = Form(""),
):
    services.update_user(db, user, username)
    return RedirectResponse("/settings", status_code=303)


@app.post("/account/password")
def change_password(
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
    actual: str = Form(""),
    nueva: str = Form(""),
    repetida: str = Form(""),
):
    """Cambia la contraseña y cierra TODAS las sesiones del usuario.

    No hace falta recorrer sesiones: la firma de la cookie depende del hash de
    la contraseña, así que al cambiarlo ninguna cookie anterior vale ya. Esta
    misma también se borra y se manda a entrar de nuevo con la contraseña nueva.
    """
    try:
        services.change_password(db, user, actual, nueva, repetida)
    except ValueError as exc:
        return RedirectResponse(f"/settings?clave={quote(str(exc))}", status_code=303)
    response = RedirectResponse("/login?cambiada=1", status_code=303)
    response.delete_cookie(auth.COOKIE_NAME)
    return response


# --- JSON API (con sesión) -------------------------------------------------
@app.get("/api/status")
def api_status(db: Session = Depends(get_db), user: User = Depends(require_user)):
    g = services.global_stats(db, user.id)
    return JSONResponse(
        {
            "user": user.username,
            "searches": g.searches,
            "enabled": g.enabled,
            "assets": g.assets,
            "total_mb": g.total_mb,
            "by_agency": g.agencies,
            "jobs": _scheduler_jobs(),
        }
    )


@app.get("/api/searches")
def api_searches(db: Session = Depends(get_db), user: User = Depends(require_user)):
    out = []
    for st in services.all_search_stats(db, user.id):
        s = st.search
        out.append(
            {
                "id": s.id,
                "name": s.name,
                "agency": s.agency,
                "kind": s.kind,
                "query": s.query,
                "cadence_minutes": s.cadence_minutes,
                "retention": s.retention_summary(),
                "enabled": s.enabled,
                "assets": st.asset_count,
                "mb": st.total_mb,
                "last_run": s.last_run_at.isoformat() if s.last_run_at else None,
                "last_status": s.last_status,
            }
        )
    return JSONResponse(out)


def _scheduler_jobs() -> list[dict]:
    jobs = []
    for job in scheduler.get_scheduler().get_jobs():
        jobs.append(
            {
                "id": job.id,
                "next_run": job.next_run_time.isoformat() if job.next_run_time else None,
            }
        )
    return jobs


def locals_to_form(values: dict) -> dict:
    keys = [
        "name",
        "agency",
        "kind",
        "query",
        "cadence_minutes",
        "retention_mode",
        "retention_months",
        "retention_mb",
        "enabled",
    ]
    return {k: values[k] for k in keys}
