"""Las pausas de cortesía dejan de ser un metrónomo exacto.

``HttpAdapter.polite_pause`` dormía siempre ``PAGE_DELAY``; Getty, siempre
``DETAIL_DELAY``. Ahora cada pausa lleva un extra aleatorio (nunca menor que el
mínimo) para que el tráfico no sea reconocible por su regularidad. Además, todas
las peticiones HTTP de una misma agencia guardan un hueco mínimo: la ráfaga de
fichas y fotos seguidas fue lo que disparó el 429 de Getty del 12-12-2026.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from app.ingest import getty, http_base
from app.ingest.base import RawAsset
from app.ingest.fetcher import FetchError
from app.ingest.http_base import HttpAdapterError


class _AdaptadorHTTP(http_base.HttpAdapter):
    agency = "ap"

    def search(self, **kwargs):  # pragma: no cover - no se usa aquí
        return []

    def download(self, asset, dest_dir):  # pragma: no cover - no se usa aquí
        raise NotImplementedError


def test_polite_pause_reparte_del_minimo_al_minimo_mas_el_extra(monkeypatch):
    capturado = {}

    def _spread(base, spread):
        capturado.update(base=base, spread=spread)
        return base + spread * 0.5

    dormido: list[float] = []
    monkeypatch.setattr(http_base.jitter, "spread_gap", _spread)
    monkeypatch.setattr(http_base.time, "sleep", dormido.append)

    _AdaptadorHTTP(None, None).polite_pause()

    assert capturado == {"base": http_base.HttpAdapter.PAGE_DELAY, "spread": 1.0}
    assert dormido == [http_base.HttpAdapter.PAGE_DELAY + 0.5]


def test_getty_pausa_entre_fichas_con_jitter(monkeypatch):
    capturado = {}

    def _spread(base, spread):
        capturado.update(base=base, spread=spread)
        return base + spread * 0.5

    dormido: list[float] = []
    monkeypatch.setattr(getty.jitter, "spread_gap", _spread)
    monkeypatch.setattr(getty.time, "sleep", dormido.append)

    adaptador = getty.GettyAdapter(SimpleNamespace(), SimpleNamespace(), agency="getty")
    monkeypatch.setattr(adaptador, "get_html", lambda url: "<html>ni una foto</html>")
    asset = RawAsset(external_id="1", agency="getty", detail_url="https://x/detail/1")

    assert adaptador._comp_url(asset) is None
    assert capturado == {"base": getty.GettyAdapter.DETAIL_DELAY, "spread": 0.5}
    assert dormido == [getty.GettyAdapter.DETAIL_DELAY + 0.25]


def _adaptador(monkeypatch, fetcher=None):
    return getty.GettyAdapter(
        SimpleNamespace(), SimpleNamespace(fetcher=fetcher), agency="getty"
    )


def test_getty_espacia_todas_sus_peticiones(monkeypatch):
    """Dos peticiones seguidas no salen pegadas: la segunda espera el hueco."""
    monkeypatch.setattr(http_base, "_PACERS", {})
    monkeypatch.setattr(http_base, "fetch_text", lambda url: "<html>")
    esperas: list[float] = []
    monkeypatch.setattr(http_base, "_espera_ritmo", esperas.append)

    adaptador = _adaptador(monkeypatch)

    assert adaptador.get_html("https://www.gettyimages.es/a") == "<html>"
    assert esperas == []  # la primera petición no tiene hueco que guardar

    assert adaptador.get_html("https://www.gettyimages.es/b") == "<html>"
    assert len(esperas) == 1
    assert getty.GettyAdapter.REQUEST_GAP <= esperas[0] <= (
        getty.GettyAdapter.REQUEST_GAP + getty.GettyAdapter.REQUEST_SPREAD
    )


def test_getty_y_afp_comparten_el_ritmo(monkeypatch):
    """AFP va por la misma web que Getty: un solo contador, no dos."""
    monkeypatch.setattr(http_base, "_PACERS", {})
    getty_normal = getty.GettyAdapter(
        SimpleNamespace(), SimpleNamespace(fetcher=None), agency="getty"
    )
    afp = getty.GettyAdapter(
        SimpleNamespace(), SimpleNamespace(fetcher=None), agency="afp"
    )

    assert getty_normal._clave_ritmo() == afp._clave_ritmo() == "getty"


def test_la_foto_tambien_cuenta_en_el_ritmo(monkeypatch):
    """Las fotos van a otro host, pero gastan el mismo hueco de la agencia."""
    monkeypatch.setattr(http_base, "_PACERS", {})
    monkeypatch.setattr(http_base, "fetch_text", lambda url: "<html>")
    monkeypatch.setattr(http_base, "fetch", lambda url: b"jpeg")
    esperas: list[float] = []
    monkeypatch.setattr(http_base, "_espera_ritmo", esperas.append)

    adaptador = _adaptador(monkeypatch)

    adaptador.get_html("https://www.gettyimages.es/detail/1")
    adaptador._fetch_bytes("https://media.gettyimages.com/id/1/x.jpg")

    assert len(esperas) == 1
    assert esperas[0] >= getty.GettyAdapter.REQUEST_GAP


def test_un_bloqueo_deja_url_y_codigo_en_el_log(caplog, monkeypatch):
    """El 429 del aviso tiene que dejar rastro de qué petición lo provocó."""

    def _muro(url):
        raise FetchError(url, 429, "muro", retry_after="60")

    monkeypatch.setattr(http_base, "fetch_text", _muro)
    adaptador = _adaptador(monkeypatch)

    with caplog.at_level(logging.WARNING, logger="http_base"):
        with pytest.raises(HttpAdapterError):
            adaptador.get_html("https://www.gettyimages.es/search/2/image?phrase=x")

    assert "429" in caplog.text
    assert "https://www.gettyimages.es/search/2/image?phrase=x" in caplog.text


def test_un_404_no_se_registra_como_muro(caplog, monkeypatch):
    def _no_existe(url):
        raise FetchError(url, 404, "no está")

    monkeypatch.setattr(http_base, "fetch_text", _no_existe)
    adaptador = _adaptador(monkeypatch)

    with caplog.at_level(logging.WARNING, logger="http_base"):
        with pytest.raises(HttpAdapterError):
            adaptador.get_html("https://www.gettyimages.es/x")

    assert "el muro respondió" not in caplog.text
