"""Módulo de descarga propio por agencia (``agencies.<agencia>.fetcher``).

Con el ajuste, Getty/AFP piden páginas y fotos con el ``fetch`` del fichero
configurado; sin él, curl de serie. Un módulo roto da un error que lo nombra.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app import config
from app.ingest import fetch_externo, http_base
from app.ingest.getty import GettyAdapter
from app.ingest.http_base import HttpAdapterError


@pytest.fixture(autouse=True)
def _sin_cache():
    fetch_externo.carga.cache_clear()
    yield
    fetch_externo.carga.cache_clear()


def _modulo(tmp_path, cuerpo: str) -> str:
    ruta = tmp_path / "mio.py"
    ruta.write_text(cuerpo, encoding="utf-8")
    return str(ruta)


def _getty(fetcher):
    return GettyAdapter(SimpleNamespace(), config.AgencyCredentials(fetcher=fetcher))


def test_con_modulo_la_pagina_sale_de_su_fetch(tmp_path, monkeypatch):
    ruta = _modulo(tmp_path, "def fetch(url, timeout):\n    return 200, ('<p>' + url + '</p>').encode()\n")
    monkeypatch.setattr(http_base, "fetch_text", lambda *a, **k: pytest.fail("no debe usar curl"))
    assert _getty(ruta).get_html("https://x.test/a") == "<p>https://x.test/a</p>"


def test_con_modulo_las_fotos_salen_de_su_fetch(tmp_path, monkeypatch):
    ruta = _modulo(tmp_path, "def fetch(url, timeout):\n    return 200, b'JPEG'\n")
    monkeypatch.setattr(http_base, "fetch", lambda *a, **k: pytest.fail("no debe usar curl"))
    assert _getty(ruta)._fetch_bytes("https://x.test/f.jpg") == b"JPEG"


def test_sin_modulo_sigue_con_curl(monkeypatch):
    monkeypatch.setattr(http_base, "fetch_text", lambda url: "curl")
    assert _getty(None).get_html("https://x.test/a") == "curl"


def test_un_403_del_modulo_conserva_el_codigo_para_el_retroceso(tmp_path):
    ruta = _modulo(tmp_path, "def fetch(url, timeout):\n    return 403, b'no'\n")
    with pytest.raises(HttpAdapterError) as e:
        _getty(ruta).get_html("https://x.test/a")
    assert e.value.status == 403


def test_una_excepcion_del_modulo_lo_nombra(tmp_path):
    ruta = _modulo(tmp_path, "def fetch(url, timeout):\n    raise OSError('sin red')\n")
    with pytest.raises(HttpAdapterError, match="mio.py falló: OSError: sin red"):
        _getty(ruta).get_html("https://x.test/a")


def test_un_modulo_sin_fetch_es_error_claro(tmp_path):
    ruta = _modulo(tmp_path, "X = 1\n")
    with pytest.raises(HttpAdapterError, match="no define fetch"):
        _getty(ruta).get_html("https://x.test/a")


def test_un_modulo_que_no_existe_es_error_claro(tmp_path):
    with pytest.raises(HttpAdapterError, match="no existe el módulo"):
        _getty(str(tmp_path / "falta.py")).get_html("https://x.test/a")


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


def test_una_ruta_relativa_cuelga_de_data_dir(carga, tmp_path):
    s = carga("agencies:\n  getty:\n    fetcher: mio.py\n")
    assert s.agencies["getty"].fetcher == str((tmp_path / "mio.py").resolve())


def test_sin_ajuste_es_none(carga):
    assert carga("agencies:\n  getty:\n    enabled: true\n").agencies["getty"].fetcher is None


def test_un_ajuste_que_no_es_py_es_error_que_nombra_la_clave(carga):
    with pytest.raises(ValueError, match="agencies.getty.fetcher"):
        carga("agencies:\n  getty:\n    fetcher: mio.txt\n")
