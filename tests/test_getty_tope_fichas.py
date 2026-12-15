"""Tope de fichas grandes de Getty/AFP por hora.

Cada foto nueva pide la ficha de detalle para sacar el comp grande; Getty
responde 429 tras ~26-40 fichas aunque vayan espaciadas, así que el límite es
por cantidad y se comparte entre Getty y AFP.
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest

from app import config
from app._vendor.webstalker.budget import RequestBudget
from app.ingest import getty
from app.ingest.base import RawAsset

_FICHA = (
    '<img src="https://media.gettyimages.com/id/1/x.jpg'
    '?s=2048x2048&amp;w=gi&amp;k=20&amp;c=ABC=">'
)
_COMP = "https://media.gettyimages.com/id/1/x.jpg?s=2048x2048&w=gi&k=20&c=ABC="


@pytest.fixture(autouse=True)
def _aislado(monkeypatch):
    monkeypatch.setattr(getty, "_PRESUPUESTOS", {})
    monkeypatch.setattr(getty.time, "sleep", lambda _s: None)


def _adaptador(tmp_path, tope: int, agency: str = "getty"):
    settings = SimpleNamespace(data_dir=tmp_path, getty_fichas_por_hora=tope)
    return getty.GettyAdapter(
        settings, SimpleNamespace(fetcher=None), agency=agency
    )


def _asset(asset_id: str = "1") -> RawAsset:
    return RawAsset(
        external_id=asset_id,
        agency="getty",
        detail_url=f"https://www.gettyimages.es/detail/{asset_id}",
        preview_url="https://media.gettyimages.com/id/1/x.jpg?s=612x612&c=612",
        thumbnail_url="https://media.gettyimages.com/id/1/x.jpg?s=612x612&c=612",
    )


def _fichas_gastadas(tmp_path) -> list:
    ruta = tmp_path / "getty_fichas.json"
    return json.loads(ruta.read_text(encoding="utf-8"))["spent"]


def test_tope_agotado_no_pide_ficha_y_download_usa_el_612(tmp_path, monkeypatch):
    ad = _adaptador(tmp_path, tope=0)
    monkeypatch.setattr(ad, "get_html", lambda url: pytest.fail("no debe pedir la ficha"))
    urls: list[str] = []
    monkeypatch.setattr(ad, "_fetch_bytes", lambda url: urls.append(url) or b"JPG")

    resultado = ad.download(_asset(), tmp_path / "salida")

    assert urls == ["https://media.gettyimages.com/id/1/x.jpg?s=612x612&c=612"]
    assert resultado.file_bytes == 6


def test_con_hueco_se_pide_la_ficha_y_se_descuenta(tmp_path, monkeypatch):
    ad = _adaptador(tmp_path, tope=1)
    llamadas: list[str] = []
    monkeypatch.setattr(ad, "get_html", lambda url: llamadas.append(url) or _FICHA)

    assert ad._comp_url(_asset()) == _COMP
    assert len(llamadas) == 1
    assert len(_fichas_gastadas(tmp_path)) == 1

    assert ad._comp_url(_asset("2")) is None
    assert len(llamadas) == 1
    assert len(_fichas_gastadas(tmp_path)) == 1


def test_tope_cero_nunca_pide_fichas(tmp_path, monkeypatch):
    ad = _adaptador(tmp_path, tope=0)
    monkeypatch.setattr(ad, "get_html", lambda url: pytest.fail("no debe pedir la ficha"))

    assert ad._comp_url(_asset()) is None
    assert ad._comp_url(_asset("2")) is None
    assert not (tmp_path / "getty_fichas.json").exists()


def test_el_estado_persiste_y_otra_instancia_lo_ve(tmp_path, monkeypatch):
    ad = _adaptador(tmp_path, tope=1)
    monkeypatch.setattr(ad, "get_html", lambda url: _FICHA)

    assert ad._comp_url(_asset()) == _COMP

    ruta = tmp_path / "getty_fichas.json"
    otra = RequestBudget(ruta, window_s=getty.FICHAS_WINDOW_S)
    assert otra.spent() == 1

    # Otra instancia del adaptador en el mismo proceso (caché limpia) lo respeta.
    monkeypatch.setattr(getty, "_PRESUPUESTOS", {})
    nuevo = _adaptador(tmp_path, tope=1)
    monkeypatch.setattr(nuevo, "get_html", lambda url: pytest.fail("sin hueco"))
    assert nuevo._comp_url(_asset("2")) is None


def test_getty_y_afp_comparten_el_mismo_tope(tmp_path, monkeypatch):
    getty_ad = _adaptador(tmp_path, tope=1, agency="getty")
    afp_ad = _adaptador(tmp_path, tope=1, agency="afp")
    monkeypatch.setattr(getty_ad, "get_html", lambda url: _FICHA)
    monkeypatch.setattr(afp_ad, "get_html", lambda url: pytest.fail("sin hueco"))

    assert getty_ad._comp_url(_asset()) == _COMP
    assert afp_ad._comp_url(_asset("2")) is None


def test_log_del_tope_sale_una_sola_vez(tmp_path, monkeypatch, caplog):
    ad = _adaptador(tmp_path, tope=0, agency="afp")
    monkeypatch.setattr(ad, "get_html", lambda url: pytest.fail("no debe pedir la ficha"))

    with caplog.at_level(logging.INFO, logger="getty"):
        assert ad._comp_url(_asset()) is None
        assert ad._comp_url(_asset("2")) is None

    mensajes = [
        r.getMessage()
        for r in caplog.records
        if "tope de 0 fichas por hora alcanzado" in r.getMessage()
    ]
    assert mensajes == [
        "afp: tope de 0 fichas por hora alcanzado; se guarda el comp de 612"
    ]


def test_load_error_avisa_en_el_log_y_sigue(tmp_path, monkeypatch, caplog):
    (tmp_path / "getty_fichas.json").write_text("no es json", encoding="utf-8")
    ad = _adaptador(tmp_path, tope=1)
    monkeypatch.setattr(ad, "get_html", lambda url: _FICHA)

    with caplog.at_level(logging.WARNING, logger="getty"):
        assert ad._comp_url(_asset()) == _COMP

    avisos = [r.getMessage() for r in caplog.records if "presupuesto ilegible" in r.getMessage()]
    assert len(avisos) == 1


@pytest.fixture()
def carga(tmp_path, monkeypatch):
    def _carga(texto: str) -> config.Settings:
        ruta = tmp_path / "config.yaml"
        ruta.write_text(f"data_dir: {tmp_path.as_posix()}\n" + texto, encoding="utf-8")
        monkeypatch.setenv("APP_CONFIG", str(ruta))
        config.get_settings.cache_clear()
        return config.get_settings()

    yield _carga
    config.get_settings.cache_clear()


def test_config_ausente_por_defecto_20(carga):
    assert carga("").getty_fichas_por_hora == 20


def test_config_cero_valido(carga):
    assert carga("getty_fichas_por_hora: 0\n").getty_fichas_por_hora == 0


def test_config_negativo_es_error_claro(carga):
    with pytest.raises(ValueError, match="getty_fichas_por_hora debe ser un entero >= 0"):
        carga("getty_fichas_por_hora: -1\n")


def test_config_no_entero_es_error_claro(carga):
    with pytest.raises(ValueError, match="getty_fichas_por_hora debe ser un entero >= 0"):
        carga("getty_fichas_por_hora: veinte\n")
