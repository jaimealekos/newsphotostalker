"""Las pausas de cortesía dejan de ser un metrónomo exacto.

``HttpAdapter.polite_pause`` dormía siempre ``PAGE_DELAY``; Getty, siempre
``DETAIL_DELAY``. Ahora cada pausa lleva un extra aleatorio (nunca menor que el
mínimo) para que el tráfico no sea reconocible por su regularidad.
"""

from __future__ import annotations

from types import SimpleNamespace

from app.ingest import getty, http_base
from app.ingest.base import RawAsset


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
