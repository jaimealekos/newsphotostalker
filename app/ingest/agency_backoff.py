"""Retroceso por agencia ante un 429 o un 403, persistido entre ejecuciones.

Un 429 (demasiadas peticiones) o un 403 (muro anti-bots) no se arreglan
insistiendo a los 15 segundos; al contrario, insistir empeora la reputación.
Aquí vive el estado de cada agencia HTTP (AP, Getty, AFP), guardado en
``data_dir/agency_backoff.json``: sube un escalón de ``STORE_LADDER`` (30 min →
24 h) con cada bloqueo y vuelve a cero con un éxito. El runner lo consulta antes
de pedir: si la agencia está bloqueada, no hay red. Reuters (Playwright) no pasa
por aquí; su sesión se cuida aparte.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path

from .._vendor.webstalker import backoff, classify
from ..config import get_settings

log = logging.getLogger("agency_backoff")

#: Nombre del fichero de estado dentro de ``data_dir``.
ARCHIVO = "agency_backoff.json"


def _ruta() -> Path:
    return Path(get_settings().data_dir) / ARCHIVO


def _parse(texto: object) -> datetime | None:
    if not isinstance(texto, str):
        return None
    try:
        return datetime.fromisoformat(texto)
    except ValueError:
        return None


def _carga() -> dict:
    """Lee el estado; fichero ausente o ilegible = sin estado, con aviso."""
    ruta = _ruta()
    try:
        datos = json.loads(ruta.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        log.warning("no se pudo leer el retroceso por agencia (%s): %s", ruta, exc)
        return {}
    if not isinstance(datos, dict):
        log.warning("el retroceso por agencia no es un objeto JSON (%s); se ignora", ruta)
        return {}
    return datos


def _estado(agencia: str, datos: dict) -> backoff.BackoffState:
    entrada = datos.get(agencia)
    if not isinstance(entrada, dict):
        return backoff.BackoffState()
    try:
        nivel = int(entrada.get("level", 0))
    except (TypeError, ValueError):
        nivel = 0
    return backoff.BackoffState(
        level=max(0, nivel),
        blocked_until=_parse(entrada.get("blocked_until")),
        last_block_at=_parse(entrada.get("last_block_at")),
    )


def _entrada(estado: backoff.BackoffState) -> dict:
    return {
        "level": estado.level,
        "blocked_until": estado.blocked_until.isoformat() if estado.blocked_until else None,
        "last_block_at": estado.last_block_at.isoformat() if estado.last_block_at else None,
    }


def _guarda(datos: dict) -> None:
    """Escritura atómica: fichero temporal + ``os.replace``."""
    ruta = _ruta()
    ruta.parent.mkdir(parents=True, exist_ok=True)
    temporal = ruta.with_name(ruta.name + ".tmp")
    temporal.write_text(json.dumps(datos, indent=2), encoding="utf-8")
    os.replace(temporal, ruta)


def blocked_until(agencia: str, ahora: datetime) -> datetime | None:
    """Hasta cuándo está bloqueada la agencia; ``None`` si no lo está."""
    estado = _estado(agencia, _carga())
    return estado.blocked_until if backoff.is_blocked(estado, ahora) else None


def register_block(
    agencia: str, ahora: datetime, retry_after: str | None, status: int | None = None
) -> backoff.BackoffState:
    """Anota un bloqueo (429/403) y devuelve el estado resultante.

    ``retry_after`` es la cabecera del servidor, si la mandó: se respeta como
    mínimo sin saltarse el último escalón. ``status`` queda guardado para saber
    después si el bloqueo fue un 429 (la agencia pide ritmo) o un 403 (muro).
    """
    datos = _carga()
    estado = backoff.register_block(
        _estado(agencia, datos),
        backoff.STORE_LADDER,
        ahora,
        min_delay=classify.parse_retry_after(retry_after, ahora),
    )
    datos[agencia] = {**_entrada(estado), "last_status": status}
    _guarda(datos)
    return estado


def ultimo_status(agencia: str) -> int | None:
    """Código HTTP del último bloqueo anotado (429, 403), si se conoce."""
    entrada = _carga().get(agencia)
    if not isinstance(entrada, dict):
        return None
    valor = entrada.get("last_status")
    return valor if isinstance(valor, int) else None


def register_success(agencia: str) -> backoff.BackoffState:
    """Un éxito reinicia la escalera de la agencia (``STORE_LADDER``)."""
    datos = _carga()
    estado = backoff.register_success(_estado(agencia, datos), backoff.STORE_LADDER)
    datos[agencia] = _entrada(estado)
    _guarda(datos)
    return estado
