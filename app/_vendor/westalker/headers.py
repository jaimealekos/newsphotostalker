"""Cabeceras base de una navegación HTML y User-Agent de Chrome vigente.

Ver docs/modulos/headers.md. Un solo sitio donde mantener al día un User-Agent
de Chrome que no caduque: la fuente de verdad es la API pública de versiones de
Google (la consulta la pone quien llama, con su transporte) y, sin red o si
falla, se estima por calendario quedándose siempre por detrás de la real. Sin
dependencias; los clientes con huella TLS propia (curl_cffi con `impersonate`)
ponen su propio User-Agent y piden las cabeceras sin `user_agent`.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

ACCEPT_HTML = (
    "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,"
    "image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7"
)
ACCEPT_LANGUAGE_ES = "es-ES,es;q=0.9"

CHROME_CADENCE_DAYS = 28
CHROME_VERSION_HISTORY_URL = (
    "https://versionhistory.googleapis.com/v1/chrome/platforms/win/channels/stable/"
    "versions/all/releases?filter=endtime=none"
)
CHROME_CACHE_MAX_AGE = timedelta(days=7)


@dataclass(frozen=True)
class ChromeAnchor:
    """Versión mayor de Chrome y día en que llegó a la mayoría del canal estable."""

    major: int
    on: date


# Chrome 154 llegó a la mayoría del canal estable de Windows el 22-09-2026.
# Si Chrome acelera el ritmo, la estimación se queda atrás a propósito: pasarse
# (anunciar una versión que aún no existe) delataría más.
CHROME_ANCHOR = ChromeAnchor(major=154, on=date(2026, 9, 22))


def estimate_chrome_major(
    on: date,
    anchor: ChromeAnchor = CHROME_ANCHOR,
    cadence_days: int = CHROME_CADENCE_DAYS,
) -> int:
    """Versión mayor estimada por calendario desde `anchor`, sin pasarse nunca.

    Cada `cadence_days` transcurridos sobre `anchor.on` suma una versión. Antes
    del ancla y para fechas dentro del primer tramo devuelve `anchor.major`.
    """
    if cadence_days < 1:
        raise ValueError(
            f"cadence_days fuera de rango: {cadence_days}; admite >= 1"
        )
    return anchor.major + max(0, (on - anchor.on).days // cadence_days)


def chrome_user_agent(major: int) -> str:
    """User-Agent con formato reducido de Chrome para la versión `major`."""
    if major < 1:
        raise ValueError(f"major fuera de rango: {major}; admite >= 1")
    return (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
    )


def parse_version_history(text: str) -> int:
    """Versión mayor que hoy tiene la mayoría de usuarios, según el JSON de la API.

    Suma el campo `fraction` (ausente = 0) de cada release por versión mayor y
    devuelve la mayor con más suma; un empate se resuelve con la versión más
    baja. Es la versión desplegada, no la que empieza a desplegarse.
    """
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"historial de versiones no es JSON: {exc}") from exc

    releases = data.get("releases") if isinstance(data, dict) else None
    if not isinstance(releases, list) or not releases:
        raise ValueError("historial de versiones sin lista 'releases' con datos")

    totals: dict[int, float] = {}
    for release in releases:
        if not isinstance(release, dict):
            continue
        version = release.get("version")
        if not isinstance(version, str):
            continue
        major_text = version.split(".", 1)[0]
        if not major_text.isdigit():
            continue
        fraction = release.get("fraction", 0)
        if type(fraction) not in (int, float):
            fraction = 0
        major = int(major_text)
        totals[major] = totals.get(major, 0.0) + float(fraction)

    if not totals:
        raise ValueError("ninguna version analizable en 'releases'")
    return max(totals, key=lambda major: (totals[major], -major))


@dataclass(frozen=True)
class ChromeResolution:
    """Versión mayor resuelta, de dónde salió y, si falló la API, por qué."""

    major: int
    source: str            # "cache" | "api" | "estimate"
    error: str | None      # motivo si la API falló; None si no


@dataclass(frozen=True)
class _Cache:
    major: int
    fresh: bool


def _read_cache(cache_path: Path, now: datetime, max_age: timedelta) -> _Cache | None:
    """Caché leída y validada; `None` si falta o está corrupta (y se consulta la API)."""
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        major = raw["major"]
        checked_at = datetime.fromisoformat(raw["checked_at"])
        if type(major) is not int:
            return None
        return _Cache(major=major, fresh=now - checked_at < max_age)
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _write_cache(cache_path: Path, major: int, now: datetime) -> None:
    """Caché escrita de forma atómica; un `OSError` al escribir se propaga."""
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cache_path.with_name(cache_path.name + ".tmp")
    tmp_path.write_text(
        json.dumps({"major": major, "checked_at": now.isoformat()}),
        encoding="utf-8",
    )
    os.replace(tmp_path, cache_path)


def resolve_chrome_major(
    cache_path: Path,
    fetch: Callable[[str], str],
    now: datetime,
    *,
    max_age: timedelta = CHROME_CACHE_MAX_AGE,
    anchor: ChromeAnchor = CHROME_ANCHOR,
) -> ChromeResolution:
    """Resuelve la versión mayor de Chrome con caché semanal y estimación de respaldo.

    1. Caché fresca → `source="cache"` sin llamar a `fetch`.
    2. Sin caché útil → `fetch(URL)` y `parse_version_history`; si el resultado
       no es anterior al ancla, escribe la caché y devuelve `source="api"`.
    3. Si `fetch`, el análisis o la comprobación fallan → `source="estimate"`
       con el motivo y la mayor entre la caché vieja (si la había) y la
       estimación. No se escribe la caché: el siguiente intento vuelve a consultar.
    """
    if now.tzinfo is None:
        raise ValueError("now debe llevar zona horaria (tzinfo)")

    cached = _read_cache(cache_path, now, max_age)
    if cached is not None and cached.fresh:
        return ChromeResolution(major=cached.major, source="cache", error=None)
    cached_major = cached.major if cached is not None else None

    try:
        major = parse_version_history(fetch(CHROME_VERSION_HISTORY_URL))
        if major < anchor.major:
            raise ValueError(
                f"la API devolvió Chrome {major}, anterior al ancla {anchor.major}"
            )
    except Exception as exc:  # noqa: BLE001 - cualquier fallo se resuelve estimando
        estimate = estimate_chrome_major(now.date(), anchor)
        return ChromeResolution(
            major=max(cached_major or 0, estimate),
            source="estimate",
            error=str(exc),
        )

    _write_cache(cache_path, major, now)
    return ChromeResolution(major=major, source="api", error=None)


def html_headers(
    *,
    user_agent: str | None = None,
    accept_language: str = ACCEPT_LANGUAGE_ES,
) -> dict[str, str]:
    """Cabeceras base de una navegación HTML, diccionario nuevo en cada llamada.

    Sin `User-Agent` por defecto: curl_cffi con `impersonate` pone el suyo,
    coherente con su huella TLS, e instastalker debe usar el del navegador que
    creó la cookie. No añade cabeceras `Sec-Fetch-*` ni `sec-ch-ua`.
    """
    headers = {
        "Accept": ACCEPT_HTML,
        "Accept-Language": accept_language,
    }
    if user_agent is not None:
        headers["User-Agent"] = user_agent
    return headers
