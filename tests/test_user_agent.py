"""El User-Agent de Chrome se mantiene al día solo (webstalker.headers).

Antes era una constante congelada en Chrome 126; ahora la fuente de verdad es la
API de versiones de Google, consultada como mucho una vez por semana y con
estimación de calendario de respaldo. Sin red real: curl va falseado.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.ingest import fetcher

#: Recorte del JSON real de versionhistory.googleapis.com (154 va primero con
#: diferencia: es la que tiene la mayoría del canal estable).
EJEMPLO_API = json.dumps(
    {
        "releases": [
            {"version": "154.0.8037.58", "fraction": 0.495},
            {"version": "154.0.8037.59", "fraction": 0.2475},
            {"version": "154.0.8037.92", "fraction": 0.2475},
            {"version": "154.0.8037.93", "fraction": 1},
            {"version": "153.0.8010.55", "fraction": 0.005},
            {"version": "155.0.8059.12", "fraction": 0.005},
        ]
    }
).encode()


class _Proc:
    def __init__(self, stdout: bytes = b""):
        self.stdout = stdout
        self.stderr = b""


def _cache(tmp_path, major: int, checked_at: datetime):
    (tmp_path / fetcher.CHROME_CACHE_FILE).write_text(
        json.dumps({"major": major, "checked_at": checked_at.isoformat()}),
        encoding="utf-8",
    )


def _settings(tmp_path):
    return SimpleNamespace(data_dir=tmp_path)


@pytest.fixture(autouse=True)
def _sin_memo(monkeypatch):
    """El memo del estimado es global de proceso: cada prueba parte limpia."""
    monkeypatch.setattr(fetcher, "_estimated_ua", None)
    monkeypatch.setattr(fetcher, "_estimated_ua_until", None)


def test_con_cache_fresca_no_se_llama_a_curl(tmp_path, monkeypatch):
    _cache(tmp_path, major=154, checked_at=datetime.now(timezone.utc))
    monkeypatch.setattr(fetcher, "get_settings", lambda: _settings(tmp_path))
    llamadas = []

    def _run(cmd, capture_output=True, timeout=None):
        llamadas.append(cmd)
        return _Proc()

    monkeypatch.setattr(fetcher.subprocess, "run", _run)

    assert "Chrome/154.0.0.0" in fetcher.current_user_agent()
    assert llamadas == []


def test_sin_cache_consulta_la_api_de_google(tmp_path, monkeypatch):
    monkeypatch.setattr(fetcher, "get_settings", lambda: _settings(tmp_path))
    comandos = []

    def _run(cmd, capture_output=True, timeout=None):
        comandos.append(cmd)
        return _Proc(EJEMPLO_API + b"\n200\n")

    monkeypatch.setattr(fetcher.subprocess, "run", _run)

    ua = fetcher.current_user_agent()

    assert "Chrome/154.0.0.0" in ua
    assert len(comandos) == 1
    assert any("versionhistory.googleapis.com" in parte for parte in comandos[0])
    assert (tmp_path / fetcher.CHROME_CACHE_FILE).exists()

    # La petición a Google va con el UA estimado (no recursa pidiendo el real).
    pos = comandos[0].index("--user-agent")
    estimado = fetcher.ua.chrome_user_agent(
        fetcher.ua.estimate_chrome_major(datetime.now(timezone.utc).date())
    )
    assert comandos[0][pos + 1] == estimado


def test_sin_red_usa_el_estimado_y_avisa(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(fetcher, "get_settings", lambda: _settings(tmp_path))
    monkeypatch.setattr(fetcher.subprocess, "run", lambda *a, **k: _Proc(b""))

    with caplog.at_level(logging.WARNING):
        ua = fetcher.current_user_agent()

    estimado = fetcher.ua.chrome_user_agent(
        fetcher.ua.estimate_chrome_major(datetime.now(timezone.utc).date())
    )
    assert ua == estimado
    assert "no se pudo consultar" in caplog.text
    # La caché no se escribe: el siguiente intento vuelve a consultar la API.
    assert not (tmp_path / fetcher.CHROME_CACHE_FILE).exists()


def test_sin_red_memoiza_el_estimado_y_no_repite_el_aviso(tmp_path, monkeypatch, caplog):
    """Sin red, el estimado se recuerda una hora: ni se vuelve a pedir a Google
    en cada fetch, ni se repite el aviso."""
    monkeypatch.setattr(fetcher, "get_settings", lambda: _settings(tmp_path))
    llamadas: list = []

    def _run(cmd, capture_output=True, timeout=None):
        llamadas.append(cmd)
        return _Proc(b"")

    monkeypatch.setattr(fetcher.subprocess, "run", _run)

    with caplog.at_level(logging.WARNING):
        primero = fetcher.current_user_agent()
    with caplog.at_level(logging.WARNING):
        segundo = fetcher.current_user_agent()

    assert primero == segundo
    assert len(llamadas) == 1
    assert caplog.text.count("no se pudo consultar") == 1


def test_el_memo_caduca_y_vuelve_a_consultar(tmp_path, monkeypatch):
    monkeypatch.setattr(fetcher, "get_settings", lambda: _settings(tmp_path))
    llamadas: list = []

    def _run(cmd, capture_output=True, timeout=None):
        llamadas.append(cmd)
        return _Proc(b"")

    monkeypatch.setattr(fetcher.subprocess, "run", _run)

    fetcher.current_user_agent()
    # Fuerza el vencimiento del memo.
    monkeypatch.setattr(
        fetcher,
        "_estimated_ua_until",
        datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    fetcher.current_user_agent()

    assert len(llamadas) == 2


def test_la_cache_vieja_se_reconsulta(tmp_path, monkeypatch):
    from datetime import timedelta

    _cache(tmp_path, major=120, checked_at=datetime.now(timezone.utc) - timedelta(days=30))
    monkeypatch.setattr(fetcher, "get_settings", lambda: _settings(tmp_path))
    monkeypatch.setattr(
        fetcher.subprocess, "run", lambda *a, **k: _Proc(EJEMPLO_API + b"\n200\n")
    )

    assert "Chrome/154.0.0.0" in fetcher.current_user_agent()
