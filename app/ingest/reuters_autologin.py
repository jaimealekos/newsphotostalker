"""Login automático de Reuters cuando el keep-alive confirma que la sesión cayó.

En agosto de 2026 un re-login automático baneó la cuenta por IP: se lanzaba desde
cada búsqueda y cada keep-alive mientras la sesión estaba caída, contra el muro
de DataDome, y acumuló intentos fallidos. Este módulo existe para que eso no se
repita. Sus frenos, todos obligatorios:

* **Un intento por caída confirmada**, y solo desde el keep-alive (que tiene el
  lock del navegador). La búsqueda no llama nunca a :func:`intenta_login`.
* **Nunca tras un fallo** hasta que un humano entre a mano (el login humano
  posterior queda anotado en ``reuters_sesion.json``).
* **Pausa mínima** entre dos intentos, salga como salga el anterior.
* **Nunca con el captcha a la vista**: si aparece, no se teclea nada.
* El intento se anota en disco **antes** de teclear; sin registro no hay freno,
  así que si no se puede anotar, no se intenta.

La contraseña (y el usuario) no salen jamás en logs, avisos ni ``detalle``.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .reuters import ALL_URL, ESPERA_TRAS_RECARGA_MS, MARCADOR_CAPTCHA

log = logging.getLogger("reuters_autologin")

#: Página de login de Reuters Connect.
LOGIN_URL = "https://www.reutersconnect.com/login"

#: Formulario del primer paso (visto el 27-10-2026: ``signIn``, con el campo
#: ``username`` y un botón «Continue»). El segundo paso, el de la contraseña,
#: vive en ``auth.thomsonreuters.com``.
SEL_FORM_USUARIO = "form[name='signIn']"
SEL_USUARIO = "input[name='username']"
SEL_ENVIAR = "button[type='submit']"
SEL_CLAVE = "input[type='password']"
SEL_RECHAZAR_COOKIES = "#onetrust-reject-all-handler"

#: Esperas, en milisegundos.
ESPERA_TRAS_CARGA_MS = 4000      # tras cargar la página de login
ESPERA_COOKIES_MS = 1000         # tras rechazar el aviso de cookies
ESPERA_VUELTA_MS = 60000         # a que Reuters devuelva a reutersconnect.com

#: Valores del campo ``estado`` de :class:`Resultado`.
OK = "ok"
DESACTIVADO = "desactivado"
SIN_CREDENCIALES = "sin_credenciales"
PAUSA = "pausa"
BLOQUEADO = "bloqueado"
CAPTCHA = "captcha"
ERROR = "error"      # fallo ANTES de enviar la contraseña: no cuenta como intento
FALLO = "fallo"      # fallo DESPUÉS de enviarla: Reuters lo cuenta

#: Estados intermedios que quedan en disco mientras dura el intento. Si el
#: proceso muere (o no se puede escribir el resultado final), se quedan: el
#: desenlace es desconocido y, por si Reuters ya contó la contraseña, bloquean
#: como un fallo hasta que un humano entre a mano.
EN_CURSO = "en_curso"
CLAVE_ENVIADA = "clave_enviada"
DESENLACE_DESCONOCIDO = (FALLO, EN_CURSO, CLAVE_ENVIADA)


@dataclass
class Resultado:
    estado: str
    detalle: str


def _ruta_estado(settings) -> Path:
    return Path(settings.data_dir) / "reuters_autologin.json"


def _lee_estado(settings) -> dict | None:
    """El estado en disco, o None si el fichero NO existe.

    Un fichero que existe pero no se puede leer o no es un objeto JSON lanza
    ``ValueError``: sin historial fiable no hay freno, y quien llama no intenta.
    """
    try:
        dato = json.loads(_ruta_estado(settings).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ValueError(f"estado ilegible: {exc}") from exc
    if not isinstance(dato, dict):
        raise ValueError("estado ilegible: no es un objeto JSON")
    return dato


def _escribe_estado(settings, estado: dict) -> bool:
    """Guarda el estado, de forma atómica (temporal + ``os.replace``): un corte
    nunca deja el fichero a medias. False (con aviso en el log) si no se pudo."""
    try:
        ruta = _ruta_estado(settings)
        ruta.parent.mkdir(parents=True, exist_ok=True)
        temporal = ruta.with_suffix(".json.tmp")
        temporal.write_text(json.dumps(estado, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(temporal, ruta)
        return True
    except (OSError, ValueError) as exc:
        log.warning("no se pudo escribir el estado del login automático: %s", exc)
        return False


def _fecha(texto) -> datetime | None:
    try:
        fecha = datetime.fromisoformat(texto)
    except (TypeError, ValueError):
        return None
    return fecha if fecha.tzinfo else fecha.replace(tzinfo=timezone.utc)


def _login_humano_posterior(settings, intento: datetime) -> bool:
    """¿Hay un login humano anotado más reciente que ese intento?"""
    from . import keepalive  # aquí dentro: evita el ciclo con keepalive

    try:
        dato = json.loads(keepalive._ruta_login_humano(settings).read_text())
    except (OSError, ValueError, AttributeError):
        return False
    login = _fecha(dato.get("ultimo_login_humano")) if isinstance(dato, dict) else None
    return login is not None and login > intento


def _bloqueo_previo(settings) -> tuple[Resultado | None, datetime | None]:
    """Lo que dice el historial en disco: (bloqueo, fecha del último intento).

    Bloqueo no nulo = no se teclea la contraseña: estado ilegible, fecha
    ilegible, o un fallo (o intento a medias) sin login humano posterior.
    """
    try:
        estado = _lee_estado(settings)
    except ValueError as exc:
        return (
            Resultado(
                BLOQUEADO,
                f"{exc}; revisa o borra reuters_autologin.json tras entrar a mano",
            ),
            None,
        )
    if estado is None:
        return None, None  # nunca se ha intentado
    intento = _fecha(estado.get("ultimo_intento"))
    if intento is None:
        return (
            Resultado(
                BLOQUEADO,
                "la fecha del último intento es ilegible; revisa o borra "
                "reuters_autologin.json tras entrar a mano",
            ),
            None,
        )
    if estado.get("resultado") in DESENLACE_DESCONOCIDO and not _login_humano_posterior(
        settings, intento
    ):
        return (
            Resultado(
                BLOQUEADO,
                "falló (o quedó a medias) el último login automático; "
                "no se reintenta hasta que entres a mano",
            ),
            intento,
        )
    return None, intento


def clave_bloqueada(settings) -> bool:
    """¿Está prohibido autorrellenar la contraseña? Lo usa el login asistido."""
    return _bloqueo_previo(settings)[0] is not None


def puede_intentar(settings) -> Resultado | None:
    """None si se puede intentar el login; si no, el motivo."""
    if not settings.reuters_autologin:
        return Resultado(DESACTIVADO, "el login automático está desactivado en la configuración")
    if not settings.credentials_for("reuters").has_login:
        return Resultado(SIN_CREDENCIALES, "faltan usuario y contraseña de Reuters en la configuración")

    bloqueo, intento = _bloqueo_previo(settings)
    if bloqueo is not None:
        return bloqueo
    if intento is None:
        return None  # nunca se ha intentado
    pausa = timedelta(hours=settings.reuters_autologin_pausa_horas)
    if datetime.now(timezone.utc) - intento < pausa:
        return Resultado(
            PAUSA,
            f"último intento el {intento.isoformat(timespec='minutes')}; "
            f"pausa de {settings.reuters_autologin_pausa_horas} h entre intentos",
        )
    return None


def _limpia(texto: str, cred) -> str:
    """Quita del texto la contraseña y el usuario: no salen en ningún sitio."""
    for secreto in (cred.password, cred.username):
        if secreto:
            texto = texto.replace(secreto, "***")
    return texto


def _acaba(settings, cred, intento: str, estado: str, detalle: str) -> Resultado:
    """Guarda el resultado en disco y en el log, ya sin secretos.

    Si no se puede escribir, el disco conserva el estado intermedio
    (``en_curso`` o ``clave_enviada``), que bloquea hasta el login humano.
    """
    detalle = _limpia(detalle, cred)
    if not _escribe_estado(
        settings, {"ultimo_intento": intento, "resultado": estado, "detalle": detalle}
    ):
        log.warning(
            "no se pudo guardar el resultado del login automático (%s); en disco "
            "queda el estado intermedio, que bloquea hasta que entres a mano",
            estado,
        )
    log.warning("login automático de Reuters: %s (%s)", estado, detalle)
    return Resultado(estado, detalle)


def _hay_captcha(adapter) -> bool:
    """¿Hay captcha a la vista? Mira la página él mismo, sin pasar por
    ``adapter._datadome_challenge`` (que se traga las excepciones y devuelve
    False). Si no se puede comprobar, se da por hay: no se teclea a ciegas."""
    try:
        return MARCADOR_CAPTCHA in (adapter.page.content() or "").lower()
    except Exception as exc:  # noqa: BLE001 - sin comprobación fiable, se asume captcha
        log.warning("no se pudo comprobar el captcha (%s); se asume que está", type(exc).__name__)
        return True


def _rechaza_cookies(page) -> None:
    if page.query_selector(SEL_RECHAZAR_COOKIES):
        page.click(SEL_RECHAZAR_COOKIES)
        page.wait_for_timeout(ESPERA_COOKIES_MS)


def _en_reuters(url: str) -> bool:
    """¿Es una página de Reuters Connect (y no el login ni el servidor de auth)?"""
    return "reutersconnect.com" in url and "/login" not in url


def _paso_usuario(settings, adapter, cred) -> Resultado | None:
    """Carga el login y envía el usuario. Un Resultado si hay que parar; None si sigue."""
    page = adapter.page
    causa = ""
    page.goto(LOGIN_URL, wait_until="domcontentloaded")
    page.wait_for_timeout(ESPERA_TRAS_CARGA_MS)
    _rechaza_cookies(page)
    if _hay_captcha(adapter):
        return Resultado(CAPTCHA, "captcha de DataDome en el login; no se ha tecleado nada")

    page.fill(f"{SEL_FORM_USUARIO} {SEL_USUARIO}", cred.username)
    page.click(f"{SEL_FORM_USUARIO} {SEL_ENVIAR}")
    try:
        page.wait_for_selector(SEL_CLAVE, timeout=settings.playwright.timeout_ms)
        campo_clave = True
    except Exception as exc:  # noqa: BLE001 - un timeout o un cierre: se clasifica abajo
        campo_clave = False
        causa = type(exc).__name__
    if _hay_captcha(adapter):
        return Resultado(CAPTCHA, "captcha de DataDome tras enviar el usuario; no se ha tecleado la contraseña")
    if not campo_clave:
        return Resultado(
            ERROR, f"no apareció el campo de la contraseña tras enviar el usuario ({causa})"
        )
    return None


def _paso_clave(settings, adapter, cred) -> Resultado:
    """Envía la contraseña y comprueba que la sesión quedó viva. Desde aquí, todo
    desenlace que no sea ``ok`` es ``fallo``."""
    page = adapter.page
    page.fill(SEL_CLAVE, cred.password)
    # Enter en el propio campo: un botón submit global sería también el de otros
    # formularios de la página (el aviso de cookies).
    page.press(SEL_CLAVE, "Enter")
    page.wait_for_url(_en_reuters, timeout=ESPERA_VUELTA_MS)
    page.goto(ALL_URL, wait_until="domcontentloaded")
    page.wait_for_timeout(ESPERA_TRAS_RECARGA_MS)
    if adapter.estado_sesion() != "viva":
        return Resultado(FALLO, "se envió la contraseña pero la sesión no quedó viva")
    return Resultado(OK, "sesión rehecha")


def intenta_login(settings, adapter) -> Resultado:
    """Un intento de login con la página del adaptador ya abierto.

    Lo llama el keep-alive, que tiene el lock del navegador. Nunca lanza.
    """
    motivo = puede_intentar(settings)
    if motivo is not None:
        return motivo

    cred = settings.credentials_for("reuters")
    ahora = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if not _escribe_estado(
        settings, {"ultimo_intento": ahora, "resultado": EN_CURSO, "detalle": ""}
    ):
        return Resultado(ERROR, "no se pudo anotar el intento en disco; sin registro no se intenta")

    clave_enviada = False
    try:
        parada = _paso_usuario(settings, adapter, cred)
        if parada is not None:
            return _acaba(settings, cred, ahora, parada.estado, parada.detalle)
        clave_enviada = True  # a partir de aquí cualquier excepción ya cuenta como fallo
        # Antes de teclear la contraseña: si el proceso muere ahora, el disco dice
        # que pudo enviarse y el siguiente tick no reintenta.
        _escribe_estado(
            settings, {"ultimo_intento": ahora, "resultado": CLAVE_ENVIADA, "detalle": ""}
        )
        resultado = _paso_clave(settings, adapter, cred)
    except Exception as exc:  # noqa: BLE001 - el login nunca tumba al keep-alive
        estado = FALLO if clave_enviada else ERROR
        return _acaba(settings, cred, ahora, estado, f"{type(exc).__name__}: {exc}")

    if resultado.estado == OK:
        from . import keepalive  # aquí dentro: evita el ciclo con keepalive

        keepalive.marca_login_humano(settings, via="login automático")
    return _acaba(settings, cred, ahora, resultado.estado, resultado.detalle)
