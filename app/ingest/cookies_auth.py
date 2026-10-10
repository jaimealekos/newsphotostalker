"""Rastro de las cookies de acceso de Reuters, para diagnosticar con datos.

La sesión de Reuters vive de que las cookies de ``auth.thomsonreuters.com``
(``auth0``, ``rcp_auth0_ciamToken``, ``mexlogin``…) se renueven solas cada
~1 día. El keep-alive las refresca cargando la home logueada, pero cuando la
sesión muere no quedaba ninguna prueba de CUÁNDO dejaron de renovarse. Este
módulo apunta en cada pasada qué cookies de acceso hay y cuándo caducan —jamás
su valor— en ``<data_dir>/reuters_cookies.jsonl``, y sabe resumir la última
renovación vista para el aviso de sesión caída.

Es un EXTRA: cualquier fallo (contexto de Playwright ajeno, disco lleno) se
registra con ``log.warning`` y no se propaga. Nunca tumba el keep-alive.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("cookies_auth")

#: Cuántas anotaciones se conservan. A una por hora son ~3 semanas de historial:
#: suficiente para ver varios ciclos reales de renovación sin que el fichero
#: crezca sin freno.
MAX_ENTRADAS = 500

#: Fragmento de dominio que identifica las cookies de acceso de Reuters.
_DOMINIO = "thomsonreuters.com"


def _ruta(settings) -> Path:
    return Path(settings.data_dir) / "reuters_cookies.jsonl"


def _iso(epoch) -> str | None:
    """Epoch de Playwright a ISO UTC en segundos, o None si la cookie es de sesión.

    Playwright usa ``-1`` (y a veces ``None``) para las cookies de sesión, que no
    caducan en una fecha concreta.
    """
    try:
        if not epoch or float(epoch) <= 0:
            return None
        return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat(
            timespec="seconds"
        )
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _muestra(iso: str | None) -> str:
    """Formatea un ISO guardado como ``2026-10-09T04:00Z`` (la frase es humana)."""
    if not iso:
        return "?"
    try:
        momento = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return str(iso)
    if momento.tzinfo is None:
        momento = momento.replace(tzinfo=timezone.utc)
    return momento.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def _recorta(ruta: Path) -> None:
    """Deja solo las últimas :data:`MAX_ENTRADAS` líneas del historial."""
    lineas = ruta.read_text(encoding="utf-8").splitlines()
    if len(lineas) > MAX_ENTRADAS:
        ruta.write_text("\n".join(lineas[-MAX_ENTRADAS:]) + "\n", encoding="utf-8")


def anota(settings, context, estado: str) -> None:
    """Anota las cookies de acceso del contexto y su caducidad, sin sus valores.

    ``estado`` es el desenlace de la clasificación del keep-alive (viva,
    challenge o caida); se guarda tal cual para poder correlacionarlo luego.
    """
    try:
        cookies: dict[str, str | None] = {}
        for cookie in context.cookies():
            if _DOMINIO in (cookie.get("domain") or ""):
                cookies[cookie.get("name")] = _iso(cookie.get("expires"))
        entrada = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "estado": estado,
            "cookies": cookies,
        }
        ruta = _ruta(settings)
        ruta.parent.mkdir(parents=True, exist_ok=True)
        with ruta.open("a", encoding="utf-8") as fichero:
            fichero.write(json.dumps(entrada) + "\n")
        _recorta(ruta)
    except Exception as exc:  # noqa: BLE001 - el rastro es un extra, nunca tumba el keep-alive
        log.warning(
            "no se pudieron anotar las cookies de acceso de Reuters (%s): "
            "revisa permisos y espacio de data_dir",
            exc,
        )


def _lee(settings) -> list[dict]:
    """Historial anotado, saltándose las líneas corruptas. [] si no hay nada.

    Solo se aceptan objetos JSON con ``cookies`` como diccionario: una línea con
    un número o una lista (fichero editado a mano, escritura a medias) no debe
    llegar a :func:`resumen`, que daría por buenas estructuras que no lo son.
    """
    try:
        texto = _ruta(settings).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        # Mismo criterio que dias_desde_login_humano: el resumen es un extra y
        # nunca debe impedir que salga el aviso de sesión caída.
        log.warning("no se pudo leer reuters_cookies.jsonl: %s; revisa permisos de data_dir", exc)
        return []
    entradas: list[dict] = []
    for numero, linea in enumerate(texto.splitlines(), start=1):
        try:
            dato = json.loads(linea)
        except ValueError:
            log.warning("reuters_cookies.jsonl: línea %d no es JSON; se salta", numero)
            continue
        if not isinstance(dato, dict) or not isinstance(dato.get("cookies"), dict):
            log.warning(
                "reuters_cookies.jsonl: línea %d no es una entrada válida; se salta",
                numero,
            )
            continue
        entradas.append(dato)
    return entradas


def resumen(settings) -> str:
    """Frase para el aviso de sesión caída, o "" si no hay historial.

    Localiza la última entrada en la que cambió la caducidad de alguna cookie
    de acceso respecto a la anterior (= renovación vista) y fecha también la
    última comprobación. Si nunca cambió, lo dice; si en la última entrada no
    había cookies de acceso, también.
    """
    entradas = _lee(settings)
    if not entradas:
        return ""
    ultima = entradas[-1]
    ts_ultima = _muestra(ultima.get("ts"))
    extra = "" if ultima.get("cookies") else " En la última comprobación no había cookies de acceso."

    renovacion = None
    for i in range(1, len(entradas)):
        previas = entradas[i - 1].get("cookies") or {}
        actuales = entradas[i].get("cookies") or {}
        cambiadas = [
            actuales[nombre]
            for nombre in actuales
            if nombre in previas and previas[nombre] != actuales[nombre]
        ]
        if cambiadas:
            caducidades = [c for c in cambiadas if c]
            renovacion = (entradas[i].get("ts"), max(caducidades) if caducidades else None)

    if renovacion is None:
        desde = _muestra(entradas[0].get("ts"))
        return (
            f"No se ha visto ninguna renovación de las cookies de acceso desde {desde}. "
            f"Última comprobación con cookies de acceso: {ts_ultima}.{extra}"
        )

    ts_ren, caducidad = renovacion
    frase_cad = f" (caducaban {_muestra(caducidad)})" if caducidad else ""
    return (
        f"Última renovación vista de las cookies de acceso: {_muestra(ts_ren)}{frase_cad}. "
        f"Última comprobación con cookies de acceso: {ts_ultima}.{extra}"
    )
