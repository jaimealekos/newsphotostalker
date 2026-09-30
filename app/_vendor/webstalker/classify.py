"""Clasificación de respuestas HTTP y detección de muros anti-bots.

Ver docs/modulos/classify.md. Traduce código, `Location` y cuerpo a un
vocabulario común que dice si reintentar, retroceder o parar. Sin red y sin
dependencias; las entradas de tipo incorrecto no se validan, como fija el
contrato. Las reglas propias de un sitio (JSON de Instagram, etc.) se quedan
en cada programa.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from enum import StrEnum


class Outcome(StrEnum):
    """Resultado común de una respuesta HTTP, guardable como texto."""

    OK = "ok"
    REDIRECT = "redirect"
    TRANSIENT = "transient"          # sin respuesta, 408 o 5xx: reintentar
    RATE_LIMITED = "rate_limited"    # 429: escalera de retroceso
    BLOCKED = "blocked"              # 403 o muro anti-bots: escalera de retroceso
    AUTH_REQUIRED = "auth_required"  # 401 o redirección al login: parar, humano
    NOT_FOUND = "not_found"          # 404, 410
    BAD_REQUEST = "bad_request"      # resto de 4xx
    UNKNOWN = "unknown"


BOT_WALL_MARKERS: dict[str, tuple[str, ...]] = {
    "cloudflare": ("cf-chl", "challenge-platform/h/", "<title>just a moment"),
    "datadome": ("captcha-delivery.com",),
    "amazon": ("validatecaptcha",),
}


def detect_bot_wall(body: str) -> str | None:
    """Nombre del primer muro anti-bots que encaja en `body`, o `None`.

    Los marcadores ya están en minúsculas y se buscan sobre `body.lower()`.
    El orden de comprobación es el del diccionario `BOT_WALL_MARKERS`.
    """
    lowered = body.lower()
    for wall, markers in BOT_WALL_MARKERS.items():
        if any(marker in lowered for marker in markers):
            return wall
    return None


def classify_status(
    status: int,
    location: str | None = None,
    *,
    login_markers: tuple[str, ...] = (),
) -> Outcome:
    """Traduce código y `Location` a `Outcome`, en el orden que fija el contrato.

    `login_markers` solo importa en las redirecciones 3xx: si `location`
    contiene alguno, la redirección es en realidad un login (AUTH_REQUIRED).
    """
    if status == 0:
        return Outcome.TRANSIENT
    if 200 <= status < 300:
        return Outcome.OK
    if 300 <= status < 400:
        if location is not None and any(marker in location for marker in login_markers):
            return Outcome.AUTH_REQUIRED
        return Outcome.REDIRECT
    if status == 401:
        return Outcome.AUTH_REQUIRED
    if status == 403:
        return Outcome.BLOCKED
    if status in (404, 410):
        return Outcome.NOT_FOUND
    if status == 408:
        return Outcome.TRANSIENT
    if status == 429:
        return Outcome.RATE_LIMITED
    if 400 <= status < 500:
        return Outcome.BAD_REQUEST
    if 500 <= status < 600:
        return Outcome.TRANSIENT
    return Outcome.UNKNOWN


def classify_response(
    status: int,
    body: str | None = None,
    location: str | None = None,
    *,
    login_markers: tuple[str, ...] = (),
) -> Outcome:
    """Como `classify_status`, pero un muro anti-bots en el cuerpo manda.

    Cloudflare sirve su reto con 403, 503 o incluso 200: si `body` no es `None`
    y `detect_bot_wall` encuentra un muro, el resultado es BLOCKED sea cual sea
    el código.
    """
    if body is not None and detect_bot_wall(body) is not None:
        return Outcome.BLOCKED
    return classify_status(status, location, login_markers=login_markers)


def parse_retry_after(value: str | None, now: datetime) -> timedelta | None:
    """Espera que pide la cabecera `Retry-After`, o `None` si no hay pista útil.

    Admite segundos enteros (con espacios alrededor) y fecha HTTP. Un valor
    ilegible no es un error de quien llama: simplemente no hay pista. Una fecha
    ya pasada equivale a cero. `now` debe llevar zona horaria.
    """
    if now.tzinfo is None:
        raise ValueError("now debe llevar zona horaria (tzinfo)")
    if value is None:
        return None

    text = value.strip()
    if not text:
        return None

    try:
        seconds = int(text)
    except ValueError:
        seconds = None
    if seconds is not None:
        return None if seconds < 0 else timedelta(seconds=seconds)

    try:
        fecha = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if fecha is None or fecha.tzinfo is None:
        return None
    return max(timedelta(0), fecha - now)
