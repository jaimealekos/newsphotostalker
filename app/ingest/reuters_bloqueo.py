"""Pausa de Reuters cuando DataDome bloquea la IP del servidor.

DataDome puede servir la página «El acceso está restringido temporalmente»
(visto el 31-10-2026 en ZOETROPE). No es un captcha: nadie puede pasarla, ni a
mano ni en automático, y cada visita mientras dura puede alargarla. Al verla, la
app anota una pausa de ``reuters_bloqueo_pausa_horas`` en
``data/reuters_bloqueo.json``, avisa una sola vez y no vuelve a tocar Reuters
hasta que caduque. No hay borrado manual: la pausa caduca sola.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import alerts
from .live_base import BloqueoIpError

log = logging.getLogger("reuters_bloqueo")

ASUNTO_AVISO = "[newsphotostalker] Reuters ha bloqueado la IP del servidor"

#: Ante un fichero ilegible no se sabe cuándo acaba la pausa: se da por activa
#: este tiempo desde su última modificación (ante la duda, no se toca Reuters).
PAUSA_FICHERO_ILEGIBLE = timedelta(hours=24)


def _ruta(settings) -> Path:
    return Path(settings.data_dir) / "reuters_bloqueo.json"


def _ahora() -> datetime:
    """Reloj de la pausa; costura para las pruebas."""
    return datetime.now(timezone.utc)


def _hora_local(momento: datetime) -> str:
    return momento.astimezone().strftime("%d-%m-%Y %H:%M")


def frase_pausa(hasta: datetime | None) -> str:
    """«Reuters ha bloqueado la IP; espera hasta <hora>», para errores y estado."""
    if hasta is None:
        return "Reuters ha bloqueado la IP; no se pudo anotar la pausa (mira el log)"
    return f"Reuters ha bloqueado la IP; espera hasta {_hora_local(hasta)}"


def _lee_hasta(ruta: Path) -> datetime:
    """El ``hasta`` del fichero; ``ValueError`` si no se entiende."""
    try:
        dato = json.loads(ruta.read_text(encoding="utf-8"))
        hasta = datetime.fromisoformat(dato["hasta"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"{type(exc).__name__}: {exc}") from exc
    return hasta if hasta.tzinfo else hasta.replace(tzinfo=timezone.utc)


def activo(settings) -> datetime | None:
    """El ``hasta`` si la pausa sigue vigente, o None.

    Un fichero ilegible cuenta como pausa activa hasta
    :data:`PAUSA_FICHERO_ILEGIBLE` después de su última modificación.
    """
    ruta = _ruta(settings)
    try:
        if not ruta.exists():
            return None
        hasta = _lee_hasta(ruta)
    except (ValueError, OSError) as exc:
        try:
            modificado = datetime.fromtimestamp(ruta.stat().st_mtime, timezone.utc)
        except OSError:
            modificado = _ahora()
        hasta = modificado + PAUSA_FICHERO_ILEGIBLE
        log.warning(
            "%s ilegible (%s); se da por activa hasta %s. Bórralo si ya no hace falta.",
            ruta.name, exc, hasta.isoformat(timespec="minutes"),
        )
    return hasta if hasta > _ahora() else None


def _escribe(ruta: Path, dato: dict) -> None:
    """Escritura atómica (temporal + ``os.replace``) en UTF-8."""
    ruta.parent.mkdir(parents=True, exist_ok=True)
    temporal = ruta.with_suffix(".json.tmp")
    temporal.write_text(json.dumps(dato, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(temporal, ruta)


def anota(settings, donde: str) -> bool:
    """Abre la pausa y avisa. True si es nueva; False si ya había una (no se alarga).

    Si no se puede escribir el fichero, se registra el error y se devuelve False
    sin avisar: sin fichero cada tick volvería a abrir pausa y a avisar.
    """
    if activo(settings) is not None:
        return False
    desde = _ahora()
    hasta = desde + timedelta(hours=settings.reuters_bloqueo_pausa_horas)
    try:
        _escribe(_ruta(settings), {
            "desde": desde.isoformat(timespec="seconds"),
            "hasta": hasta.isoformat(timespec="seconds"),
            "donde": donde,
        })
    except OSError as exc:
        log.error(
            "no se pudo anotar la pausa por bloqueo de IP en %s: %s. Comprueba que "
            "data_dir existe y es escribible.", _ruta(settings), exc,
        )
        return False
    log.warning("Reuters ha bloqueado la IP (visto en %s); pausa hasta %s", donde, hasta.isoformat())
    alerts.informa(settings, ASUNTO_AVISO, _cuerpo_aviso(donde, hasta))
    return True


def _cuerpo_aviso(donde: str, hasta: datetime) -> str:
    return (
        f"Reuters (DataDome) ha bloqueado la IP del servidor; visto en: {donde}.\n\n"
        "No es un captcha: nadie puede pasarlo, ni a mano ni en automático, y cada "
        "visita mientras dura el bloqueo puede alargarlo.\n\n"
        "No hay que hacer nada. La app no toca Reuters hasta "
        f"{_hora_local(hasta)}; al acabar la pausa el keep-alive vuelve a mirar solo."
    )


def error_por_bloqueo(settings, donde: str) -> BloqueoIpError:
    """Anota el bloqueo visto y devuelve el error que lo cuenta (para ``raise``)."""
    anota(settings, donde)
    return BloqueoIpError(frase_pausa(activo(settings)))
