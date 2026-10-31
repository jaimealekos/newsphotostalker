"""Login asistido de Reuters: el humano abre un enlace y resuelve el captcha.

Cuando la sesión cae y el login automático se topa con el captcha de DataDome,
este módulo lleva el resto. Un flujo, en un hilo y con el lock de los runs
(``runner._RUN_LOCK``) durante toda su vida:

1. arranca x11vnc (contraseña aleatoria, solo localhost) y websockify sobre el
   display ``:99`` del contenedor; los dos se paran siempre al acabar;
2. abre el adaptador de Reuters con la ventana visible, en ``/login``;
3. espera a que el humano resuelva el captcha; con la página limpia, teclea el
   usuario y luego la contraseña, con los pasos de :mod:`reuters_autologin`;
4. con la sesión viva, anota el login humano, rearma el canal de la sesión y avisa.

Frenos (los de :mod:`reuters_autologin` siguen valiendo):

* nunca se teclea con el captcha a la vista;
* la contraseña se envía como mucho una vez por flujo, y nunca si el estado de
  ``reuters_autologin`` está bloqueado: el humano la teclea en el noVNC;
* un solo flujo a la vez;
* ni la contraseña de Reuters ni la de VNC salen en logs ni en el estado.
"""

from __future__ import annotations

import logging
import os
import secrets
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import alerts
from . import keepalive, reuters_autologin, reuters_bloqueo
from .reuters_autologin import (
    CLAVE_ENVIADA,
    LOGIN_URL,
    SEL_CLAVE,
    SEL_ENVIAR,
    SEL_FORM_USUARIO,
    SEL_USUARIO,
)
from .live_base import BloqueoIpError
from .runner import _RUN_LOCK

log = logging.getLogger("reuters_asistido")

#: Fases del estado.
INACTIVO = "inactivo"
ARRANCANDO = "arrancando"
CAPTCHA = "captcha"          # captcha a la vista: espera al humano
TRABAJANDO = "trabajando"    # la app rellena o espera la vuelta a Reuters
MANUAL = "manual"            # el humano teclea la contraseña
OK = "ok"
CADUCADO = "caducado"
ERROR = "error"
ACTIVAS = (ARRANCANDO, CAPTCHA, TRABAJANDO, MANUAL)

#: Display virtual del contenedor (lo levanta with-xvfb.sh) y puertos de VNC.
DISPLAY = ":99"
PUERTO_VNC = 5900
PUERTO_NOVNC = 6080
DIR_NOVNC = "/usr/share/novnc"
ESPERA_ARRANQUE_VNC_S = 1.0      # margen para ver si x11vnc/websockify mueren al nacer
ESPERA_PARADA_S = 6              # a que un proceso termine antes de matarlo
ESPERA_LOCK_S = 120              # a que una búsqueda suelte el perfil
SONDEO_MS = 3000                 # cada cuánto se mira la página
#: Una sesión rehecha hace poco no se vuelve a abrir al recargar la página.
OK_RECIENTE_S = 600
#: La contraseña de VNC solo usa 8 caracteres (límite del protocolo).
LARGO_CLAVE_VNC = 8
ALFABETO_CLAVE = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"


@dataclass
class Estado:
    """Qué hace el flujo. Sin secretos: se serializa tal cual al navegador."""

    fase: str = INACTIVO
    mensaje: str = ""
    limite: datetime | None = None
    actualizado: datetime | None = None
    vnc_listo: bool = False

    @property
    def activo(self) -> bool:
        return self.fase in ACTIVAS

    def como_dict(self) -> dict:
        reciente = (
            self.fase == OK
            and self.actualizado is not None
            and (datetime.now(timezone.utc) - self.actualizado).total_seconds() < OK_RECIENTE_S
        )
        return {
            "fase": self.fase,
            "mensaje": self.mensaje,
            "activo": self.activo,
            "vnc_listo": self.vnc_listo,
            "reiniciable": not self.activo and not reciente,
            "limite": self.limite.isoformat(timespec="seconds") if self.limite else None,
        }


@dataclass
class _Vnc:
    """Los procesos de VNC de un flujo y el fichero temporal con su contraseña."""

    procesos: list = field(default_factory=list)
    ruta_clave: Path | None = None


@dataclass
class _Pasos:
    """Qué ha hecho ya la app en este flujo: cada paso, como mucho una vez."""

    usuario_enviado: bool = False
    clave_cerrada: bool = False   # enviada, o prohibido enviarla


_ESTADO = Estado()
_CLAVE_VNC: str | None = None
_CERROJO = threading.Lock()   # protege _ESTADO y _CLAVE_VNC


def _ahora() -> float:
    """Reloj monotónico del límite; costura para las pruebas."""
    return time.monotonic()


def estado() -> dict:
    """El estado actual, listo para JSON."""
    with _CERROJO:
        return _ESTADO.como_dict()


def _pone(fase: str, mensaje: str, *, limite: datetime | None = None, vnc_listo: bool | None = None) -> None:
    with _CERROJO:
        repetido = _ESTADO.fase == fase and _ESTADO.mensaje == mensaje
        _ESTADO.fase = fase
        _ESTADO.mensaje = mensaje
        _ESTADO.actualizado = datetime.now(timezone.utc)
        if limite is not None:
            _ESTADO.limite = limite
        if vnc_listo is not None:
            _ESTADO.vnc_listo = vnc_listo
    if not repetido:  # el sondeo repite la misma fase cada pocos segundos
        log.info("login asistido de Reuters: %s - %s", fase, mensaje)


def enlace_novnc(settings, host: str) -> str | None:
    """El enlace a noVNC con la contraseña de VNC, o None si no hay flujo con VNC.

    Solo lo pinta la página del panel (autenticada): no va en el estado JSON ni
    en los avisos.
    """
    with _CERROJO:
        clave = _CLAVE_VNC
        listo = _ESTADO.activo and _ESTADO.vnc_listo
    if not listo or not clave:
        return None
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    base = settings.novnc_url or f"http://{host}:{PUERTO_NOVNC}/vnc.html"
    separador = "&" if "?" in base else "?"
    return f"{base}{separador}autoconnect=1&password={clave}"


def enlace_panel(settings) -> str:
    """El enlace a la página del flujo, para los avisos."""
    ruta = "/reuters/asistido"
    if settings.panel_url:
        return settings.panel_url.rstrip("/") + ruta
    return ruta


def arranca(settings) -> dict:
    """Lanza el flujo en un hilo, salvo que ya haya uno: entonces devuelve el suyo."""
    global _CLAVE_VNC
    with _CERROJO:
        if _ESTADO.activo:
            return _ESTADO.como_dict()
        hasta = reuters_bloqueo.activo(settings)
        if hasta is not None:  # IP bloqueada: no se lanza nada, ni siquiera el VNC
            _ESTADO.fase = ERROR
            _ESTADO.mensaje = reuters_bloqueo.frase_pausa(hasta)
            _ESTADO.actualizado = datetime.now(timezone.utc)
            _ESTADO.vnc_listo = False
            return _ESTADO.como_dict()
        _CLAVE_VNC = None
        _ESTADO.vnc_listo = False
        _ESTADO.fase = ARRANCANDO
        _ESTADO.mensaje = "arrancando el login asistido…"
        _ESTADO.actualizado = datetime.now(timezone.utc)
        _ESTADO.limite = None
        hilo = threading.Thread(
            target=_flujo, args=(settings,), name="reuters-asistido", daemon=True
        )
        hilo.start()
        return _ESTADO.como_dict()


# --- procesos de VNC -------------------------------------------------------


def _clave_vnc() -> str:
    return "".join(secrets.choice(ALFABETO_CLAVE) for _ in range(LARGO_CLAVE_VNC))


def _arranca_vnc(clave: str) -> _Vnc:
    """x11vnc (solo localhost, con contraseña) y websockify hacia él.

    La contraseña va en un fichero temporal de solo lectura para el dueño, no en
    la línea de órdenes, donde la vería cualquier ``ps``.
    """
    vnc = _Vnc()
    descriptor, ruta = tempfile.mkstemp(prefix="vnc-", suffix=".pw")
    vnc.ruta_clave = Path(ruta)
    with os.fdopen(descriptor, "w", encoding="ascii") as fichero:
        fichero.write(clave + "\n")
    try:
        ordenes = [
            ["x11vnc", "-display", DISPLAY, "-localhost", "-forever", "-shared", "-quiet",
             "-rfbport", str(PUERTO_VNC), "-passwdfile", ruta],
            ["websockify", "--web", DIR_NOVNC, str(PUERTO_NOVNC), f"localhost:{PUERTO_VNC}"],
        ]
        for orden in ordenes:
            vnc.procesos.append(
                subprocess.Popen(orden, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            )
        time.sleep(ESPERA_ARRANQUE_VNC_S)
        for proceso, orden in zip(vnc.procesos, ordenes):
            if proceso.poll() is not None:
                raise RuntimeError(
                    f"{orden[0]} se cerró al arrancar (código {proceso.returncode}); "
                    "comprueba que la imagen lo trae y que el display :99 existe"
                )
    except BaseException:
        _para_vnc(vnc)
        raise
    return vnc


def _para_vnc(vnc: _Vnc | None) -> None:
    """Para los procesos de VNC y borra el fichero de la contraseña. Nunca lanza."""
    if vnc is None:
        return
    for proceso in vnc.procesos:
        try:
            if proceso.poll() is None:
                proceso.terminate()
                try:
                    proceso.wait(timeout=ESPERA_PARADA_S)
                except subprocess.TimeoutExpired:
                    proceso.kill()
        except Exception as exc:  # noqa: BLE001 - hay que seguir parando el resto
            log.warning("no se pudo parar un proceso de VNC: %s", type(exc).__name__)
    if vnc.ruta_clave is not None:
        try:
            vnc.ruta_clave.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("no se pudo borrar el fichero temporal de VNC: %s", exc)


# --- el flujo --------------------------------------------------------------


def _abre_adaptador(settings):
    """El adaptador de Reuters con la ventana visible (la verá el humano por VNC)."""
    from .reuters import ReutersAdapter

    adapter = ReutersAdapter(settings, settings.credentials_for("reuters"))
    adapter.requires_login = False  # open() no debe forzar el login
    adapter.show_window = True
    adapter.open()
    return adapter


def _limpia(texto: str, cred, clave_vnc: str | None) -> str:
    """Quita del texto las contraseñas (Reuters y VNC) y el usuario."""
    texto = reuters_autologin._limpia(texto, cred)
    if clave_vnc:
        texto = texto.replace(clave_vnc, "***")
    return texto


def _flujo(settings) -> None:
    """El hilo del flujo: lock de los runs, VNC, sesión y cierre pase lo que pase."""
    global _CLAVE_VNC
    cred = settings.credentials_for("reuters")
    clave_vnc = _clave_vnc()
    minutos = settings.reuters_asistido_minutos
    edad = keepalive.dias_desde_login_humano(settings)
    vnc = None
    con_lock = False
    final = (ERROR, "el flujo acabó sin resultado")
    try:
        _pone(ARRANCANDO, "esperando a que el navegador esté libre…")
        con_lock = _RUN_LOCK.acquire(timeout=ESPERA_LOCK_S)
        if not con_lock:
            final = (ERROR, "hay una búsqueda en marcha; vuelve a abrir el enlace en un minuto")
            return
        limite = _ahora() + minutos * 60
        _pone(
            ARRANCANDO,
            "arrancando VNC…",
            limite=datetime.now(timezone.utc) + timedelta(minutes=minutos),
        )
        vnc = _arranca_vnc(clave_vnc)
        with _CERROJO:
            _CLAVE_VNC = clave_vnc
        _pone(ARRANCANDO, "abriendo Reuters…", vnc_listo=True)
        if _sesion_asistida(settings, cred, limite):
            _exito(settings, edad)
            final = (OK, "sesión de Reuters rehecha; las búsquedas siguen")
        else:
            final = (CADUCADO, f"caducado tras {minutos} min; vuelve a abrir el enlace")
    except BloqueoIpError as exc:  # visto a mitad: la pausa ya está anotada
        final = (ERROR, str(exc))
    except Exception as exc:  # noqa: BLE001 - el flujo nunca tumba el servidor
        detalle = _limpia(f"{type(exc).__name__}: {exc}", cred, clave_vnc)
        log.error("login asistido de Reuters falló: %s", detalle)
        final = (ERROR, f"{detalle}; vuelve a abrir el enlace")
    finally:
        _para_vnc(vnc)
        with _CERROJO:
            _CLAVE_VNC = None
        if con_lock:
            _RUN_LOCK.release()
        _pone(final[0], final[1], vnc_listo=False)


def _sesion_asistida(settings, cred, limite: float) -> bool:
    """Abre Reuters y conduce el login hasta la sesión viva. False = límite agotado."""
    adapter = _abre_adaptador(settings)
    try:
        return _conduce(settings, adapter, cred, limite)
    finally:
        try:
            adapter.close()
        except Exception as exc:  # noqa: BLE001 - no tapa el resultado del flujo
            log.warning("no se pudo cerrar el navegador del login asistido: %s", type(exc).__name__)


def _conduce(settings, adapter, cred, limite: float) -> bool:
    page = adapter.page
    page.goto(LOGIN_URL, wait_until="domcontentloaded")
    page.wait_for_timeout(reuters_autologin.ESPERA_TRAS_CARGA_MS)
    if not reuters_autologin._hay_captcha(adapter):  # ni un clic con el captcha delante
        reuters_autologin._rechaza_cookies(page)
    pasos = _Pasos()
    while _ahora() < limite:
        if _ha_entrado(adapter):
            return True
        if adapter.bloqueo_ip():  # no es un captcha: nadie lo pasa, se acaba ya
            raise reuters_bloqueo.error_por_bloqueo(settings, "login asistido")
        if reuters_autologin._hay_captcha(adapter):
            _pone(CAPTCHA, "resuelve el captcha en la ventana de noVNC")
        else:
            _avanza(settings, adapter, cred, pasos)
        page.wait_for_timeout(SONDEO_MS)
    return False


def _ha_entrado(adapter) -> bool:
    """¿De vuelta en reutersconnect.com, fuera de /login, con la sesión viva?

    Vale cualquier camino, también el del humano tecleándolo todo a mano.
    """
    if not reuters_autologin._en_reuters(adapter.page.url):
        return False
    return adapter.estado_sesion() == "viva"


def _avanza(settings, adapter, cred, pasos: _Pasos) -> None:
    """Un paso de autorrelleno con la página limpia de captcha. Cada paso, una vez."""
    page = adapter.page
    if not pasos.usuario_enviado and cred.username and page.query_selector(
        f"{SEL_FORM_USUARIO} {SEL_USUARIO}"
    ):
        pasos.usuario_enviado = True
        _pone(TRABAJANDO, "enviando el usuario…")
        page.fill(f"{SEL_FORM_USUARIO} {SEL_USUARIO}", cred.username)
        page.click(f"{SEL_FORM_USUARIO} {SEL_ENVIAR}")
        try:
            page.wait_for_selector(SEL_CLAVE, timeout=settings.playwright.timeout_ms)
        except Exception as exc:  # noqa: BLE001 - puede ser el captcha; el sondeo lo decide
            log.info("login asistido: no apareció el campo de la contraseña (%s)", type(exc).__name__)
        return
    if not pasos.clave_cerrada and page.query_selector(SEL_CLAVE):
        pasos.clave_cerrada = True
        if not _puede_teclear_clave(settings, cred):
            _pone(MANUAL, "teclea tu contraseña en la ventana de noVNC")
            return
        _pone(TRABAJANDO, "contraseña enviada; si no entra, tecléala tú en noVNC")
        page.fill(SEL_CLAVE, cred.password)
        page.press(SEL_CLAVE, "Enter")


def _puede_teclear_clave(settings, cred) -> bool:
    """¿Se puede teclear la contraseña? No si falta, si el estado está bloqueado
    o si no se puede anotar el intento antes (sin registro no hay freno)."""
    if not cred.password or reuters_autologin.clave_bloqueada(settings):
        return False
    ahora = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return reuters_autologin._escribe_estado(
        settings, {"ultimo_intento": ahora, "resultado": CLAVE_ENVIADA, "detalle": ""}
    )


def _exito(settings, edad: float | None) -> None:
    """La sesión está viva: lo anota, rearma el canal de la sesión y avisa."""
    keepalive.marca_login_humano(settings, via="login asistido")
    keepalive.marca_senal(settings, motivo="login asistido")
    alerts.vigila(settings, keepalive.CLAVE_SESION, True, "", "")
    keepalive.descarta_sospecha(settings, motivo="login asistido")
    log.warning("login asistido: sesión de Reuters rehecha")
    alerts.informa(
        settings,
        "[newsphotostalker] sesión de Reuters rehecha",
        f"La sesión aguantó {edad:.1f} días; se ha rehecho con el login asistido."
        if edad is not None
        else "Se ha rehecho la sesión de Reuters con el login asistido.",
    )
