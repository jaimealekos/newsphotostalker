"""Proxy HTTP opcional por agencia (``agencies.<agencia>.proxy``).

Las peticiones de los adaptadores por HTTP (Getty/AFP) salen por el proxy que
diga la configuración; sin él, conexión directa, como siempre.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app import config
from app.ingest import fetcher
from app.ingest.getty import GettyAdapter


class _Proc:
    def __init__(self, stdout: bytes):
        self.stdout = stdout
        self.stderr = b""


@pytest.fixture()
def curl(tmp_path, monkeypatch):
    """Captura las órdenes de curl y responde 200 con un cuerpo fijo."""
    (tmp_path / fetcher.CHROME_CACHE_FILE).write_text(
        json.dumps({"major": 154, "checked_at": datetime.now(timezone.utc).isoformat()}),
        encoding="utf-8",
    )
    monkeypatch.setattr(fetcher, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    ordenes: list[list[str]] = []

    def _run(cmd, capture_output=True, timeout=None):
        ordenes.append(cmd)
        return _Proc(b"<html></html>\n200\n")

    monkeypatch.setattr(fetcher.subprocess, "run", _run)
    return ordenes


@pytest.fixture()
def carga(tmp_path, monkeypatch):
    """Carga la configuración desde un YAML escrito en la prueba."""
    def _carga(texto: str) -> config.Settings:
        ruta = tmp_path / "config.yaml"
        ruta.write_text(texto, encoding="utf-8")
        monkeypatch.setenv("APP_CONFIG", str(ruta))
        config.get_settings.cache_clear()
        return config.get_settings()

    yield _carga
    config.get_settings.cache_clear()


def test_con_proxy_curl_lo_usa(curl):
    fetcher.fetch("https://example.test/x", proxy="http://127.0.0.1:8899")
    assert curl[0][curl[0].index("--proxy") + 1] == "http://127.0.0.1:8899"


def test_sin_proxy_curl_va_directo(curl):
    fetcher.fetch("https://example.test/x")
    assert "--proxy" not in curl[0]


def test_el_adaptador_de_getty_manda_el_proxy_de_su_agencia(curl):
    cred = config.AgencyCredentials(proxy="http://127.0.0.1:8899")
    GettyAdapter(SimpleNamespace(), cred).get_html("https://example.test/busqueda")
    assert "--proxy" in curl[0]


def test_la_configuracion_lee_el_proxy(carga):
    s = carga("agencies:\n  getty:\n    proxy: http://127.0.0.1:8899\n")
    assert s.agencies["getty"].proxy == "http://127.0.0.1:8899"


def test_sin_proxy_en_la_configuracion_es_none(carga):
    s = carga("agencies:\n  getty:\n    enabled: true\n")
    assert s.agencies["getty"].proxy is None


def test_un_proxy_que_no_es_url_http_es_error_explicito(carga):
    with pytest.raises(ValueError, match="agencies.getty.proxy"):
        carga("agencies:\n  getty:\n    proxy: 127.0.0.1:8899\n")
