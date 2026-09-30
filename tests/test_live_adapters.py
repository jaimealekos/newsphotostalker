"""Offline tests for the live adapters: URL/query building + parsing helpers.

These don't hit the network — they guard the verified request contracts
(field DSL, facet params, accent handling, date parsing) against regressions.
"""

from __future__ import annotations

from datetime import timezone

import pytest

from app.config import get_settings
from app.ingest import getty as getty_mod
from app.ingest.ap import APAdapter, _safe_date
from app.ingest.base import RawAsset
from app.ingest.getty import GettyAdapter, _find_comp, _strip_accents
from app.ingest.http_base import HttpAdapterError
from app.ingest.reuters import _parse_reuters_date


def _settings():
    return get_settings()


# --- AP -------------------------------------------------------------------
def test_ap_photographer_query_uses_field_dsl():
    ad = APAdapter(_settings(), _settings().credentials_for("ap"))
    assert ad.build_query("photographer", "Emilio Morenatti") == 'photographer.name:"Emilio Morenatti"'
    assert ad.build_query("text", "Madrid APTOPIX") == "Madrid APTOPIX"


def test_ap_detail_url_usa_query_no_st():
    """El enlace «Ver en la agencia» de cada foto de AP.

    `st` es el TIPO de búsqueda en su web, no el término: con `st` el enlace
    abría una página en blanco. Leído en el código de su propia web.
    """
    ad = APAdapter(_settings(), _settings().credentials_for("ap"))
    asset = ad._parse_item({"_source": {"itemid": "abc123"}}, "text", "x")
    assert asset is not None, "el objeto de prueba tiene que parsearse de verdad"
    assert asset.detail_url == (
        "https://newsroom.ap.org/editorial-photos-videos/search"
        "?query=abc123&mediaType=photo&st=keyword"
    )
    assert "?st=" not in asset.detail_url  # el id nunca va en `st`


def test_ap_rejects_corrupt_future_dates():
    # A year-2060 firstcreated must be ignored (falls back / None).
    assert _safe_date({"firstcreated": "2060-04-06T10:10:32Z"}) is None
    good = _safe_date({"firstcreated": "2026-07-13T04:49:01Z"})
    assert good is not None and good.year == 2026
    # falls back to arrivaldatetime when firstcreated is corrupt
    fb = _safe_date({"firstcreated": "2099-01-01T00:00:00Z", "arrivaldatetime": "2026-06-01T00:00:00Z"})
    assert fb is not None and fb.year == 2026


# --- Getty / AFP ----------------------------------------------------------
def test_getty_text_search_url():
    ad = GettyAdapter(_settings(), _settings().credentials_for("getty"), agency="getty")
    url = ad.build_search_url("text", "Spain wildfire")
    assert "phrase=Spain+wildfire" in url
    assert "collections=afp" not in url
    assert "family=editorial" in url


def test_getty_photographer_uses_artistexact():
    ad = GettyAdapter(_settings(), _settings().credentials_for("getty"), agency="getty")
    url = ad.build_search_url("photographer", "Pablo Blazquez Dominguez")
    assert "artistexact=Pablo+Blazquez+Dominguez" in url


def test_afp_restricts_to_afp_collection():
    ad = GettyAdapter(_settings(), _settings().credentials_for("afp"), agency="afp")
    url = ad.build_search_url("text", "Real Madrid")
    assert "collections=afp" in url


def test_strip_accents():
    assert _strip_accents("Óscar del Pozo") == "Oscar del Pozo"
    assert _strip_accents("Emilio Morenatti") == "Emilio Morenatti"


def test_getty_has_results_relanza_el_bloqueo(monkeypatch):
    """Un 429/403 al probar la consulta es el muro, no «no hay resultados»:
    relanzarlo en vez de probar la variante sin acentos (seguir golpeando)."""
    ad = GettyAdapter(_settings(), _settings().credentials_for("getty"), agency="getty")

    def _revienta(url):
        raise HttpAdapterError("muro", status=403)

    monkeypatch.setattr(ad, "get_html", _revienta)
    with pytest.raises(HttpAdapterError):
        ad._has_results("photographer", "Óscar del Pozo")


def test_getty_has_results_tolera_un_fallo_no_bloqueante(monkeypatch):
    ad = GettyAdapter(_settings(), _settings().credentials_for("getty"), agency="getty")

    def _revienta(url):
        raise HttpAdapterError("sin respuesta", status=0)

    monkeypatch.setattr(ad, "get_html", _revienta)
    assert ad._has_results("photographer", "Oscar del Pozo") is False


def test_getty_comp_url_relanza_el_bloqueo(monkeypatch):
    ad = GettyAdapter(_settings(), _settings().credentials_for("getty"), agency="getty")

    def _revienta(url):
        raise HttpAdapterError("rate", status=429)

    monkeypatch.setattr(ad, "get_html", _revienta)
    monkeypatch.setattr(getty_mod.time, "sleep", lambda _s: None)
    asset = RawAsset(external_id="1", agency="getty", detail_url="https://x/detail/1")

    with pytest.raises(HttpAdapterError):
        ad._comp_url(asset)


# Marcador de tarjeta en la página de resultados: el nuevo (09-2026) y el
# viejo, que se sigue aceptando por si Getty vuelve atrás o sirve los dos.
_MARCA_NUEVA = 'data-cy="gallery-mosaic-asset"'
_MARCA_VIEJA = 'data-testid="galleryMosaicAsset"'


def _tarjeta(marca: str, asset_id: str, pie: str, autor: str, credito: str, fecha: str) -> str:
    """Recorte de una tarjeta real de Getty, con su microdata schema.org.

    El `<meta itemProp="name">` del fotógrafo va pegado al `>` de su `<div>`,
    como en la página real: el parseo cuenta con ello. El crédito va aparte del
    fotógrafo para que las pruebas distingan un campo del otro.
    """
    foto = f"https://media.gettyimages.com/id/{asset_id}/es/foto/nice.jpg?s=612x612&amp;w=0&amp;k=20&amp;c=abc="
    return (
        f'<div class="OfgZcQQnPkUzuNHQ" data-slot="1" data-asset-id="{asset_id}" {marca}>'
        '<article class="WqUsY1FbBRABFTWA"><div class="gallery-asset-schema" itemScope=""'
        ' itemProp="image" itemType="http://schema.org/ImageObject">'
        f'<div itemProp="creator" itemScope="" itemType="http://schema.org/Person">'
        f'<meta itemProp="name" content="{autor}"/></div>'
        f'<meta itemProp="acquireLicensePage" content="https://www.gettyimages.es/detail/foto/{asset_id}"/>'
        f'<meta itemProp="caption" content="{pie}"/>'
        f'<meta itemProp="contentUrl" content="{foto}"/>'
        f'<meta itemProp="creditText" content="{credito}"/>'
        f'<meta itemProp="thumbnailUrl" content="{foto}"/>'
        f'<meta itemProp="uploadDate" content="{fecha}"/>'
        "</div></article></div>"
    )


def test_getty_lee_las_tarjetas_de_la_maqueta_nueva():
    """Avería de 09-2026: Getty cambió data-testid por data-cy.

    Con el marcador viejo no se encontraba ni una tarjeta y la búsqueda moría
    con «0 result cards». Esta prueba falla con el código anterior.
    """
    ad = GettyAdapter(_settings(), _settings().credentials_for("getty"), agency="getty")
    page = (
        "<html><body>"
        + _tarjeta(_MARCA_NUEVA, "2295089627", "Kristian Blummenfelt of Norway competes on the run leg.",
                   "Pablo Blazquez Dominguez", "AFP", "2026-09-13T19:22:44.396Z")
        + _tarjeta(_MARCA_NUEVA, "2295089628", "El pelotón afronta la subida final.",
                   "Oscar del Pozo", "AFP via Getty Images", "2026-09-14T08:01:02.000Z")
        + "</body></html>"
    )

    assets = ad._parse_page(page, "photographer", "Pablo Blazquez Dominguez")

    assert [a.external_id for a in assets] == ["2295089627", "2295089628"]
    primera, segunda = assets
    assert primera.caption == "Kristian Blummenfelt of Norway competes on the run leg."
    assert primera.photographer == "Pablo Blazquez Dominguez"
    assert primera.credit == "AFP"  # el crédito sale de creditText, no del fotógrafo
    assert primera.captured_at is not None
    assert (primera.captured_at.year, primera.captured_at.month, primera.captured_at.day) == (2026, 9, 13)
    assert primera.preview_url == (
        "https://media.gettyimages.com/id/2295089627/es/foto/nice.jpg?s=612x612&w=0&k=20&c=abc="
    )
    assert segunda.caption == "El pelotón afronta la subida final."
    assert segunda.photographer == "Oscar del Pozo"
    assert segunda.credit == "AFP via Getty Images"
    assert segunda.preview_url.startswith("https://media.gettyimages.com/id/2295089628/")


def test_getty_tolera_atributos_entre_el_id_y_el_marcador():
    """Si Getty reordena los atributos de la tarjeta, no puede volver a haber cero."""
    ad = GettyAdapter(_settings(), _settings().credentials_for("getty"), agency="getty")
    tarjeta = _tarjeta(_MARCA_NUEVA, "2295089629", "Con atributos por medio.",
                       "Susana Vera", "Reuters", "2026-09-15T11:30:00.000Z")
    page = tarjeta.replace(_MARCA_NUEVA, f'data-portfolio-id="7" {_MARCA_NUEVA}')

    assets = ad._parse_page(page, "text", "Madrid")

    assert [a.external_id for a in assets] == ["2295089629"]
    assert assets[0].credit == "Reuters"


def test_getty_sigue_leyendo_la_maqueta_vieja():
    """El marcador anterior se mantiene aceptado por compatibilidad."""
    ad = GettyAdapter(_settings(), _settings().credentials_for("getty"), agency="getty")
    page = _tarjeta(_MARCA_VIEJA, "2288794175", "Una foto de antes.", "Emilio Morenatti",
                    "AP", "2026-07-01T10:00:00.000Z")

    assets = ad._parse_page(page, "text", "Madrid")

    assert [a.external_id for a in assets] == ["2288794175"]
    asset = assets[0]
    assert asset.caption == "Una foto de antes."
    assert asset.photographer == "Emilio Morenatti"
    assert asset.credit == "AP"
    assert asset.captured_at is not None
    assert (asset.captured_at.year, asset.captured_at.month, asset.captured_at.day) == (2026, 7, 1)
    assert asset.preview_url == (
        "https://media.gettyimages.com/id/2288794175/es/foto/nice.jpg?s=612x612&w=0&k=20&c=abc="
    )


# --- Reuters --------------------------------------------------------------
# --- Getty: comp grande de la ficha ---------------------------------------
# El listado solo trae el JPEG de 612px y su firma va atada a ese tamaño; los
# comps de 1024/2048 van firmados aparte y solo salen en la ficha de la foto.
_FICHA = (
    '<meta content="https://media.gettyimages.com/id/2288794175/es/foto/x.jpg'
    "?s=1024x1024&amp;w=gi&amp;k=20&amp;c=MILUNO=\" property='og:image'/>"
    '{"url":"https://media.gettyimages.com/id/2288794175/es/foto/x.jpg'
    '?s=2048x2048\\u0026w=gi\\u0026k=20\\u0026c=DOSMIL="}'
    '<img src="https://media.gettyimages.com/id/9999999/es/foto/otra.jpg'
    '?s=2048x2048&amp;w=gi&amp;k=20&amp;c=RELACIONADA=">'
)


def test_getty_comp_prefiere_2048_y_desescapa_la_url():
    url = _find_comp(_FICHA, "2288794175")
    assert url.startswith("https://media.gettyimages.com/id/2288794175/")
    assert "s=2048x2048" in url and "&amp;" not in url and "\\u0026" not in url
    assert url.endswith("c=DOSMIL=")


def test_getty_comp_no_se_lleva_el_de_una_foto_relacionada():
    """La ficha enseña fotos parecidas: el id tiene que mandar."""
    assert "9999999" not in (_find_comp(_FICHA, "2288794175") or "")
    solo_relacionadas = _FICHA[_FICHA.index("<img"):]
    assert _find_comp(solo_relacionadas, "2288794175") is None


def test_getty_comp_cae_al_1024_si_no_hay_2048():
    sin_2048 = _FICHA[: _FICHA.index('{"url"')]
    assert "s=1024x1024" in _find_comp(sin_2048, "2288794175")


def test_getty_sin_comp_devuelve_none():
    assert _find_comp("<html>ni una foto</html>", "2288794175") is None


def test_reuters_date_is_day_first():
    dt = _parse_reuters_date("06/07/2026 17:23")
    assert dt is not None
    assert (dt.day, dt.month, dt.year) == (6, 7, 2026)
    assert dt.tzinfo == timezone.utc


def test_reuters_bad_date_returns_none():
    assert _parse_reuters_date("") is None
    assert _parse_reuters_date(None) is None
