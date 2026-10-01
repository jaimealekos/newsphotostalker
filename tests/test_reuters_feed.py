"""La web nueva de Reuters Connect (Next.js, 01-10-2026): feed por RSC.

El 01-10-2026 Reuters estrenó maqueta: la URL vieja ``/all?search=…`` redirige a
``/app`` y ya no hay tarjetas ``[data-qa-component]``. La búsqueda vive ahora en
``/app/feed/pictures?query=…``, las tarjetas son ``feed-asset-card`` y los datos
de cada foto ya no están en el DOM: viajan en el payload RSC de Next (primera
tanda en el HTML, siguientes en el cuerpo de un POST que dispara «Load more»).

Estas pruebas no abren navegador ni tocan la red: fijan el parseo del RSC, la
conversión a RawAsset, el filtro por autor de la búsqueda de fotógrafos y el
bucle de ``search()`` contra una página falsa.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

from app.ingest.reuters import (
    _es_del_autor,
    _item_a_asset,
    _items_del_rsc,
    _rsc_del_html,
)

ID_A = "tag:reuters.com,2026:newsml_RC2HUNAVTGA1:750200218"
ID_B = "tag:reuters.com,2026:newsml_RC2HUNAVTGA1:750200219"
ID_C = "tag:reuters.com,2026:newsml_RC2HUNAVTGA1:750200220"
ID_D = "tag:reuters.com,2026:newsml_RC2HUNAVTGA1:750200221"
ID_FORA = "tag:reuters.com,2026:newsml_RC2HUNAVTGA1:750200000"
ID_VIEJA = "tag:reuters.com,2026:newsml_RC2HUNAVTGA1:750200100"
BYLINE_ALEJANDRO = "Alejandro Martinez Velez"
QUERY_ALEJANDRO = "Alejandro Martínez Vélez"


def _item(external_id, *, byline=BYLINE_ALEJANDRO, when="2026-10-01T19:18:43.628Z", **extra):
    """Objeto RSC de una foto con los campos que usa el adaptador."""
    item = {
        "uri": external_id,
        "versionedUri": external_id,
        "headline": "Titular",
        "caption": "Pie de foto",
        "byline": byline,
        "credit": "REUTERS",
        "source": {"code": "rtrs", "name": "REUTERS"},
        "createdDateTime": when,
        "city": "Madrid",
        "country": "Spain",
        "slug": "spain-politics",
        "contentType": "picture",
        "thumbnailUrlLarge": "https://cdn1.agency.thomsonreuters.com/preview/RC/640x640?sig=abc",
        "previewUrl": "https://cdn1.agency.thomsonreuters.com/watermark/RC/800x800?sig=abc",
    }
    item.update(extra)
    return item


def _html_con_push(*items):
    """HTML con los ``self.__next_f.push`` reales (el JSON, escapado dentro)."""
    scripts = []
    for item in items:
        crudo = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
        scripts.append(
            f"<script>self.__next_f.push([1,{json.dumps(crudo, ensure_ascii=False)}])</script>"
        )
    return "<html><head>" + "".join(scripts) + "</head><body></body></html>"


def _texto_rsc(*items):
    """Cuerpo RSC de una tanda posterior: JSON compacto, sin escapar."""
    return "".join(
        json.dumps(item, ensure_ascii=False, separators=(",", ":")) for item in items
    )


# --- parseo del RSC ---------------------------------------------------------


def test_del_html_con_dos_push_salen_los_items():
    html = _html_con_push(_item(ID_A), _item(ID_B))

    items = _items_del_rsc(_rsc_del_html(html))

    assert [i["versionedUri"] for i in items] == [ID_A, ID_B]


def test_items_del_rsc_encuentra_fotos_entre_otro_texto():
    """El cuerpo RSC trae mucho más que fotos: se localizan por su inicio."""
    texto = '3:{"algo":"sin foto"}\n' + _texto_rsc(_item(ID_A)) + "\n4:fin"

    items = _items_del_rsc(texto)

    assert [i["versionedUri"] for i in items] == [ID_A]


# --- ítem -> RawAsset -------------------------------------------------------


def test_item_a_asset_campos_y_fecha_utc():
    asset = _item_a_asset(_item(ID_A), "photographer", QUERY_ALEJANDRO)

    assert asset.external_id == ID_A
    assert asset.title == "Titular"
    assert asset.caption == "Pie de foto"
    assert asset.photographer == BYLINE_ALEJANDRO
    assert asset.credit == "REUTERS"
    assert asset.captured_at == datetime(2026, 10, 1, 19, 18, 43, 628000, tzinfo=timezone.utc)
    assert asset.keywords == [QUERY_ALEJANDRO, "REUTERS"]
    assert asset.detail_url is None
    assert asset.thumbnail_url == asset.preview_url
    assert "640x640" in asset.thumbnail_url
    assert "watermark" not in asset.thumbnail_url
    assert asset.raw_metadata["source"] == "reutersconnect.com"
    assert asset.raw_metadata["distributor"] == "REUTERS"
    assert asset.raw_metadata["search_kind"] == "photographer"
    assert asset.raw_metadata["search_query"] == QUERY_ALEJANDRO


def test_item_a_asset_undefined_y_vacios_son_none():
    item = _item(ID_A, caption="$undefined", byline="$undefined", city="$undefined", slug="$undefined")

    asset = _item_a_asset(item, "text", "consulta")

    assert asset.caption == "Titular"  # cae al headline
    assert asset.photographer == "consulta"  # cae a la query
    assert asset.raw_metadata["city"] is None
    assert asset.raw_metadata["slug"] is None


def test_item_a_asset_sin_versioned_uri_se_descarta():
    assert _item_a_asset({"headline": "sin id"}, "text", "x") is None


# --- filtro por autor -------------------------------------------------------


def test_filtro_de_autor_solo_en_fotografo():
    mio = _item_a_asset(_item(ID_A), "photographer", QUERY_ALEJANDRO)
    otro = _item_a_asset(_item(ID_B, byline="Jeremy Schultz"), "photographer", QUERY_ALEJANDRO)

    assert _es_del_autor(mio, "photographer", QUERY_ALEJANDRO) is True
    assert _es_del_autor(otro, "photographer", QUERY_ALEJANDRO) is False
    assert _es_del_autor(otro, "text", QUERY_ALEJANDRO) is True


def test_filtro_de_autor_descarta_foto_sin_byline():
    """Sin byline no es del autor: ``photographer`` cae a la query, no vale."""
    sin_byline = _item_a_asset(_item(ID_B, byline="$undefined"), "photographer", QUERY_ALEJANDRO)

    assert sin_byline.raw_metadata["byline"] is None
    assert _es_del_autor(sin_byline, "photographer", QUERY_ALEJANDRO) is False


# --- search() con página falsa ---------------------------------------------


class _LocatorFalso:
    def __init__(self, page):
        self._page = page

    def wait_for(self, *, timeout=None):
        if not self._page.tandas:
            raise TimeoutError("no hay botón Load more")

    def scroll_into_view_if_needed(self):
        pass

    def click(self):
        self._page.pulsar_load_more()


class _RespuestaFalsa:
    def __init__(self, texto):
        self.url = "https://www.reutersconnect.com/app/feed/pictures?query=x"
        self.request = SimpleNamespace(method="POST", url=self.url)
        self._texto = texto

    def text(self):
        return self._texto


class _EsperaFalsa:
    """Context manager que imita ``page.expect_response``."""

    def __init__(self):
        self._respuesta = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    @property
    def value(self):
        if self._respuesta is None:
            raise RuntimeError("no llegó la respuesta esperada")
        return self._respuesta


class _PaginaFeed:
    """Lo mínimo que toca ``search()``: ni navegador, ni red."""

    def __init__(self, html, tandas):
        self._html = html
        self.tandas = list(tandas)
        self.goto_url = None
        self.pulsaciones = 0
        self._predicado = None
        self._espera = None

    def goto(self, url, **kwargs):
        self.goto_url = url

    def wait_for_timeout(self, *a, **k):
        pass

    def wait_for_selector(self, selector, timeout=None):
        return object()

    def content(self):
        return self._html

    def expect_response(self, predicado, timeout=None):
        self._predicado = predicado
        self._espera = _EsperaFalsa()
        return self._espera

    def get_by_text(self, texto, exact=False):
        assert texto == "Load more" and exact
        return _LocatorFalso(self)

    def pulsar_load_more(self):
        self.pulsaciones += 1
        if not self.tandas:
            raise RuntimeError("no quedan tandas")
        respuesta = _RespuestaFalsa(self.tandas.pop(0))
        if self._predicado(respuesta):
            self._espera._respuesta = respuesta


def _adaptador(page, tmp_path):
    from app.ingest.reuters import ReutersAdapter

    ad = ReutersAdapter.__new__(ReutersAdapter)
    ad._page = page
    ad.settings = SimpleNamespace(
        playwright=SimpleNamespace(timeout_ms=1000),
        data_dir=tmp_path,
    )
    return ad


def test_search_lee_la_primera_tanda_del_html_y_las_siguientes_del_post(tmp_path):
    page = _PaginaFeed(
        _html_con_push(_item(ID_A, when="2026-10-01T19:00:00.000Z")),
        [_texto_rsc(_item(ID_B, when="2026-10-01T18:00:00.000Z"))],
    )
    ad = _adaptador(page, tmp_path)

    assets = ad.search(kind="photographer", query=QUERY_ALEJANDRO, since=None, limit=10)

    assert page.goto_url == (
        "https://www.reutersconnect.com/app/feed/pictures"
        "?query=Alejandro+Mart%C3%ADnez+V%C3%A9lez"
    )
    assert page.pulsaciones == 1
    assert [a.external_id for a in assets] == [ID_A, ID_B]  # newest-first
    assert page._espera.value.text() == _texto_rsc(
        _item(ID_B, when="2026-10-01T18:00:00.000Z")
    )


def test_search_para_al_rebasar_el_cursor(tmp_path):
    """El cursor lo marca CUALQUIER foto del feed, aunque no sea del autor."""
    page = _PaginaFeed(
        _html_con_push(
            _item(ID_VIEJA, byline="Jeremy Schultz", when="2026-09-01T10:00:00.000Z"),
            _item(ID_A, when="2026-10-01T19:00:00.000Z"),
        ),
        [],
    )
    ad = _adaptador(page, tmp_path)

    assets = ad.search(
        kind="photographer",
        query=QUERY_ALEJANDRO,
        since=datetime(2026, 9, 15, tzinfo=timezone.utc),
        limit=10,
    )

    assert page.pulsaciones == 0
    assert [a.external_id for a in assets] == [ID_A]  # Jeremy se descarta


def test_search_respeta_el_limit(tmp_path):
    page = _PaginaFeed(
        _html_con_push(
            _item(ID_A, when="2026-10-01T19:00:00.000Z"),
            _item(ID_B, when="2026-10-01T18:00:00.000Z"),
        ),
        [],
    )
    ad = _adaptador(page, tmp_path)

    assets = ad.search(kind="text", query="x", since=None, limit=1)

    assert [a.external_id for a in assets] == [ID_A]
    assert page.pulsaciones == 0


def test_search_kind_text_no_filtra_por_autor(tmp_path):
    page = _PaginaFeed(
        _html_con_push(
            _item(ID_A, when="2026-10-01T19:00:00.000Z"),
            _item(ID_B, byline="Jeremy Schultz", when="2026-10-01T18:00:00.000Z"),
        ),
        [],
    )
    ad = _adaptador(page, tmp_path)

    assets = ad.search(kind="text", query="politics", since=None, limit=10)

    assert [a.external_id for a in assets] == [ID_A, ID_B]


def test_search_filtra_ajenas_y_el_limit_solo_cuenta_las_del_autor(tmp_path):
    """Una foto ajena MÁS reciente no se cuela ni consume 'limit'.

    Si el filtro dejara de aplicarse, limit=2 devolvería primero la ajena.
    """
    page = _PaginaFeed(
        _html_con_push(
            _item(ID_FORA, byline="Jeremy Schultz", when="2026-10-01T19:30:00.000Z"),
            _item(ID_A, when="2026-10-01T19:00:00.000Z"),
            _item(ID_B, when="2026-10-01T18:00:00.000Z"),
        ),
        [],
    )
    ad = _adaptador(page, tmp_path)

    assets = ad.search(kind="photographer", query=QUERY_ALEJANDRO, since=None, limit=2)

    assert [a.external_id for a in assets] == [ID_A, ID_B]
    assert page.pulsaciones == 0


def test_search_para_al_rebasar_el_cursor_en_una_tanda_de_load_more(tmp_path):
    """Si no parase, pulsaría una segunda vez (había otra tanda esperando)."""
    page = _PaginaFeed(
        _html_con_push(_item(ID_A, when="2026-10-01T19:00:00.000Z")),
        [
            _texto_rsc(_item(ID_VIEJA, byline="Jeremy Schultz", when="2026-09-01T10:00:00.000Z")),
            _texto_rsc(_item(ID_D, when="2026-08-01T10:00:00.000Z")),
        ],
    )
    ad = _adaptador(page, tmp_path)

    assets = ad.search(
        kind="photographer",
        query=QUERY_ALEJANDRO,
        since=datetime(2026, 9, 15, tzinfo=timezone.utc),
        limit=10,
    )

    assert page.pulsaciones == 1  # paró tras la primera tanda capturada
    assert [a.external_id for a in assets] == [ID_A]


def test_search_no_pulsa_load_more_en_la_ultima_vuelta(tmp_path, monkeypatch):
    import app.ingest.reuters as reuters

    monkeypatch.setattr(reuters, "MAX_LOAD_MORE_CLICKS", 2)
    page = _PaginaFeed(
        _html_con_push(_item(ID_A, when="2026-10-01T19:00:00.000Z")),
        [
            _texto_rsc(_item(ID_B, when="2026-10-01T18:00:00.000Z")),
            _texto_rsc(_item(ID_C, when="2026-10-01T17:00:00.000Z")),
            _texto_rsc(_item(ID_D, when="2026-10-01T16:00:00.000Z")),
        ],
    )
    ad = _adaptador(page, tmp_path)

    assets = ad.search(kind="text", query="x", since=None, limit=100)

    assert page.pulsaciones == 2  # no pulsa en la vuelta final
    assert [a.external_id for a in assets] == [ID_A, ID_B, ID_C]
