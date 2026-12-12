"""Shared plumbing for HTTP-based live adapters (no browser needed).

Getty (and AFP through it) serve fully server-rendered search pages, so plain
HTTP requests are enough — much lighter and more reliable on a server than
driving Chromium. Fetching goes through :mod:`.fetcher` (system curl), which
is the one HTTP stack Getty's bot protection consistently allowed. Si la
agencia configura ``fetcher``, se usa ese módulo propio (ver :mod:`.fetch_externo`).
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

from .._vendor.webstalker import classify, jitter, pacer
from .base import BaseAdapter, DownloadedFiles, RawAsset
from . import fetch_externo
from .fetcher import FetchError, fetch, fetch_text

log = logging.getLogger("http_base")

#: Un ritmo por clave y hueco, compartido en todo el proceso: dos adaptadores de
#: la misma agencia (Getty y AFP) suman sus peticiones al mismo contador.
_PACERS: dict[tuple[str, float, float], pacer.Pacer] = {}


def _pacer_para(clave: str, hueco: float, extra: float) -> pacer.Pacer:
    llave = (clave, hueco, extra)
    if llave not in _PACERS:
        _PACERS[llave] = pacer.Pacer(hueco, extra)
    return _PACERS[llave]


def _espera_ritmo(segundos: float) -> None:
    """Costura de pruebas: el hueco se espera de verdad solo en producción."""
    time.sleep(segundos)


class HttpAdapterError(RuntimeError):
    """Fallo de un adaptador HTTP, con el código y el `Retry-After` si los hubo.

    El runner los necesita para decidir el retroceso por agencia: un 429/403 no
    se reintenta y arranca la escalera.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        retry_after: str | None = None,
    ) -> None:
        self.status = status
        self.retry_after = retry_after
        super().__init__(message)


class HttpAdapter(BaseAdapter):
    """Base class for adapters that scrape via plain HTTP requests."""

    #: seconds to sleep between consecutive page fetches (politeness)
    PAGE_DELAY = 1.5
    #: extra random seconds on top of ``PAGE_DELAY`` so the pause is not exact
    PAGE_SPREAD = 1.0
    #: hueco mínimo entre CUALQUIER par de peticiones de la misma agencia
    #: (búsqueda, ficha y foto). 0 desactiva el ritmo.
    REQUEST_GAP = 0.0
    #: extra aleatorio sobre ``REQUEST_GAP``, para no ir con metrónomo
    REQUEST_SPREAD = 0.0
    #: clave del ritmo; las agencias que comparten muro comparten clave
    PACE_KEY: str | None = None

    def open(self) -> None:  # nothing to acquire
        pass

    def close(self) -> None:
        pass

    def _clave_ritmo(self) -> str:
        return self.PACE_KEY or self.agency

    def _pace(self) -> None:
        """Espera el hueco pendiente y anota la petición.

        Una ráfaga de peticiones seguidas (ficha más dos fotos por cada foto
        nueva, y sin pausa entre ellas) es lo que dispara el 429 de Getty; el
        adaptador lo frena con esto. Antes de cada petición, no después: si la
        petición falla, el hueco ya está contado y el siguiente reintento no
        sale pegado a la anterior.
        """
        if self.REQUEST_GAP <= 0:
            return
        clave = self._clave_ritmo()
        ritmo = _pacer_para(clave, self.REQUEST_GAP, self.REQUEST_SPREAD)
        espera = ritmo.wait_time(clave)
        if espera > 0:
            _espera_ritmo(espera)
        ritmo.mark(clave)

    def _avisa_bloqueo(self, url: str, status: int | None) -> None:
        """Deja en el log el muro tal cual: código y URL que lo provocó.

        Sin esta línea, el aviso solo dice «429» y la investigación siguiente
        vuelve a empezar de cero: no se sabe si fue la búsqueda, una ficha o la
        foto, que van a hosts distintos.
        """
        if not isinstance(status, int):
            return
        muro = (classify.Outcome.RATE_LIMITED, classify.Outcome.BLOCKED)
        if classify.classify_status(status) in muro:
            log.warning("%s: el muro respondió %s en %s", self.agency, status, url)

    def get_html(self, url: str) -> str:
        self._pace()
        try:
            if self.credentials.fetcher:
                return fetch_externo.baja(self.credentials.fetcher, url).decode("utf-8", errors="replace")
            return fetch_text(url)
        except FetchError as exc:
            self._avisa_bloqueo(url, exc.status)
            raise HttpAdapterError(
                f"{self.agency}: {exc}", status=exc.status, retry_after=exc.retry_after
            ) from exc

    def polite_pause(self) -> None:
        time.sleep(jitter.spread_gap(self.PAGE_DELAY, self.PAGE_SPREAD))

    # -- download ----------------------------------------------------------
    def download(self, asset: RawAsset, dest_dir) -> DownloadedFiles:
        dest = Path(dest_dir)
        dest.mkdir(parents=True, exist_ok=True)
        preview_path = thumb_path = None
        total = 0

        preview_url = asset.preview_url
        thumb_url = asset.thumbnail_url or preview_url
        body = None
        if preview_url:
            body = self._fetch_bytes(preview_url)
            preview_path = dest / "preview.jpg"
            preview_path.write_bytes(body)
            total += len(body)
        if thumb_url:
            thumb_path = dest / "thumb.jpg"
            if thumb_url == preview_url and body is not None:
                # Same source file — reuse bytes instead of re-downloading.
                thumb_path.write_bytes(body)
                total += len(body)
            else:
                tbody = self._fetch_bytes(thumb_url)
                thumb_path.write_bytes(tbody)
                total += len(tbody)

        if total == 0:
            raise HttpAdapterError(f"{self.agency}: no downloadable image for {asset.external_id}")
        return DownloadedFiles(
            preview_path=str(preview_path) if preview_path else None,
            thumbnail_path=str(thumb_path) if thumb_path else None,
            file_bytes=total,
        )

    def _fetch_bytes(self, url: str) -> bytes:
        self._pace()
        try:
            if self.credentials.fetcher:
                return fetch_externo.baja(self.credentials.fetcher, url)
            return fetch(url)
        except FetchError as exc:
            self._avisa_bloqueo(url, exc.status)
            raise HttpAdapterError(
                f"{self.agency}: {exc}", status=exc.status, retry_after=exc.retry_after
            ) from exc
