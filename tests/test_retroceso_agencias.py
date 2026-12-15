"""Retroceso por agencia ante 429/403 y el reintento interno del fetcher.

Un 429 (demasiadas peticiones) o un 403 (muro anti-bots) no se arreglan
insistiendo a los 15 segundos: el runner anota el bloqueo en una escalera por
agencia (30 min → 24 h) y el resto del lote se salta esa agencia sin red. El
fetcher, por su parte, solo repite los fallos sin respuesta y los 5xx.
"""

from __future__ import annotations

import json
import logging
import re
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.ingest import agency_backoff, fetcher, runner
from app.ingest.http_base import HttpAdapterError
from app.models import Search

AHORA = datetime(2026, 9, 30, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def datos(tmp_path, monkeypatch):
    """El estado de retroceso vive en un data_dir de verdad, pero de prueba."""
    monkeypatch.setattr(agency_backoff, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    return tmp_path


# --- el módulo de estado ---------------------------------------------------


def test_429_con_retry_after_bloquea_una_hora(datos):
    estado = agency_backoff.register_block("ap", AHORA, "3600")

    assert estado.level == 1
    assert estado.blocked_until == AHORA + timedelta(hours=1)
    assert agency_backoff.blocked_until("ap", AHORA + timedelta(minutes=30)) == AHORA + timedelta(hours=1)
    # En el instante exacto de vencimiento ya no está bloqueada.
    assert agency_backoff.blocked_until("ap", AHORA + timedelta(hours=1)) is None


def test_403_sin_retry_after_cae_en_el_primer_escalon(datos):
    estado = agency_backoff.register_block("ap", AHORA, None)
    assert estado.blocked_until == AHORA + timedelta(minutes=30)


def test_la_escalera_sube_y_un_exito_la_reinicia(datos):
    primero = agency_backoff.register_block("getty", AHORA, None)
    segundo = agency_backoff.register_block("getty", AHORA + timedelta(minutes=31), None)
    assert (primero.level, segundo.level) == (1, 2)
    assert segundo.blocked_until == AHORA + timedelta(minutes=31) + timedelta(minutes=60)

    assert agency_backoff.register_success("getty").level == 0

    cuarto = agency_backoff.register_block("getty", AHORA + timedelta(hours=5), None)
    assert cuarto.blocked_until == AHORA + timedelta(hours=5) + timedelta(minutes=30)


def test_el_estado_queda_como_dice_el_contrato(datos):
    agency_backoff.register_block("ap", AHORA, None)

    guardado = json.loads((datos / agency_backoff.ARCHIVO).read_text(encoding="utf-8"))
    assert set(guardado["ap"]) == {"level", "blocked_until", "last_block_at", "last_status"}
    assert guardado["ap"]["level"] == 1
    assert guardado["ap"]["blocked_until"].startswith("2026-09-30T12:30")
    assert guardado["ap"]["last_status"] is None


def test_una_agencia_no_se_contagia_de_otra(datos):
    agency_backoff.register_block("ap", AHORA, None)
    assert agency_backoff.blocked_until("getty", AHORA) is None


def test_un_fichero_ilegible_no_revienta_y_avisa(datos, caplog):
    (datos / agency_backoff.ARCHIVO).write_text("{no es json", encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        assert agency_backoff.blocked_until("ap", AHORA) is None
    assert "no se pudo leer" in caplog.text

    # Sin estado previo, el bloqueo cuenta como el primero y reescribe bien.
    assert agency_backoff.register_block("ap", AHORA, None).level == 1


# --- el fetcher ------------------------------------------------------------


class _Proc:
    def __init__(self, stdout: bytes = b""):
        self.stdout = stdout
        self.stderr = b""


def _respuesta(body: bytes, status: int, retry_after: str = "") -> bytes:
    return body + b"\n" + str(status).encode() + b"\n" + retry_after.encode()


def _cache_fresca(tmp_path):
    (tmp_path / fetcher.CHROME_CACHE_FILE).write_text(
        json.dumps({"major": 154, "checked_at": datetime.now(timezone.utc).isoformat()}),
        encoding="utf-8",
    )


def test_el_fetcher_no_repite_un_429(tmp_path, monkeypatch):
    _cache_fresca(tmp_path)
    monkeypatch.setattr(fetcher, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    llamadas: list[list[str]] = []

    def _run(cmd, capture_output=True, timeout=None):
        llamadas.append(cmd)
        return _Proc(_respuesta(b'{"error":"rate limited"}', 429, "120"))

    monkeypatch.setattr(fetcher.subprocess, "run", _run)

    with pytest.raises(fetcher.FetchError) as e:
        fetcher.fetch("https://api.test/x", retries=2)

    assert e.value.status == 429
    assert e.value.retry_after == "120"
    assert len(llamadas) == 1  # ni un reintento


def test_el_fetcher_repite_un_500(tmp_path, monkeypatch):
    _cache_fresca(tmp_path)
    monkeypatch.setattr(fetcher, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    respuestas = iter([_respuesta(b"boom", 500), _respuesta(b"ok", 200)])
    llamadas = []

    def _run(cmd, capture_output=True, timeout=None):
        llamadas.append(cmd)
        return _Proc(next(respuestas))

    monkeypatch.setattr(fetcher.subprocess, "run", _run)

    assert fetcher.fetch("https://api.test/x", retries=2) == b"ok"
    assert len(llamadas) == 2


def test_un_404_tampoco_se_repite(tmp_path, monkeypatch):
    _cache_fresca(tmp_path)
    monkeypatch.setattr(fetcher, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    llamadas = []

    def _run(cmd, capture_output=True, timeout=None):
        llamadas.append(cmd)
        return _Proc(_respuesta(b"no", 404))

    monkeypatch.setattr(fetcher.subprocess, "run", _run)
    with pytest.raises(fetcher.FetchError):
        fetcher.fetch("https://api.test/x", retries=2)
    assert len(llamadas) == 1


def test_un_200_con_cuerpo_vacio_se_reintenta(tmp_path, monkeypatch):
    """Un 200 sin cuerpo no es un éxito: se vuelve a pedir."""
    _cache_fresca(tmp_path)
    monkeypatch.setattr(fetcher, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    respuestas = iter([_respuesta(b"", 200), _respuesta(b"ok", 200)])
    llamadas = []

    def _run(cmd, capture_output=True, timeout=None):
        llamadas.append(cmd)
        return _Proc(next(respuestas))

    monkeypatch.setattr(fetcher.subprocess, "run", _run)

    assert fetcher.fetch("https://api.test/x", retries=2) == b"ok"
    assert len(llamadas) == 2


def test_un_3xx_final_se_reintenta(tmp_path, monkeypatch):
    """curl no pudo seguir la redirección: merece un segundo golpe."""
    _cache_fresca(tmp_path)
    monkeypatch.setattr(fetcher, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    respuestas = iter([_respuesta(b"", 301), _respuesta(b"ok", 200)])
    llamadas = []

    def _run(cmd, capture_output=True, timeout=None):
        llamadas.append(cmd)
        return _Proc(next(respuestas))

    monkeypatch.setattr(fetcher.subprocess, "run", _run)

    assert fetcher.fetch("https://api.test/x", retries=2) == b"ok"
    assert len(llamadas) == 2


def test_stdout_vacio_lleva_el_stderr_como_detalle(tmp_path, monkeypatch):
    _cache_fresca(tmp_path)
    monkeypatch.setattr(fetcher, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))

    class _ProcConError:
        stdout = b""
        stderr = b"curl: (7) Failed to connect to api.test"

    monkeypatch.setattr(fetcher.subprocess, "run", lambda *a, **k: _ProcConError())

    with pytest.raises(fetcher.FetchError) as e:
        fetcher.fetch("https://api.test/x", retries=0)

    assert "Failed to connect" in str(e.value)


# --- _split_response: formatos de curl --------------------------------------


def test_split_response_con_retry_after():
    assert fetcher._split_response(b"hola\n429\n120") == (b"hola", 429, "120")


def test_split_response_sin_la_linea_del_retry_after():
    """Formato anterior: cuerpo + código, sin la línea de la cabecera."""
    assert fetcher._split_response(b"hola\n200") == (b"hola", 200, None)


def test_split_response_con_curl_viejo_que_imprime_el_marcador():
    """curl sin soporte para %header{...}: el marcador literal no es un valor."""
    assert fetcher._split_response(b"hola\n429\n%header{retry-after}") == (b"hola", 429, None)


# --- las excepciones conservan el código y la pista ------------------------


def test_http_adapter_error_conserva_codigo_y_retry_after(monkeypatch):
    from app.ingest import ap, http_base

    def _revienta(url):
        raise fetcher.FetchError(url, 429, retry_after="60")

    monkeypatch.setattr(http_base, "fetch_text", _revienta)
    adapter = ap.APAdapter(SimpleNamespace(), SimpleNamespace(fetcher=None))
    with pytest.raises(HttpAdapterError) as e:
        adapter.get_html("https://x")
    assert (e.value.status, e.value.retry_after) == (429, "60")


def test_ap_conserva_codigo_y_retry_after(monkeypatch):
    from app.ingest import ap

    def _fetch(*a, **k):
        raise fetcher.FetchError(ap.SEARCH_URL, 403, retry_after="30")

    monkeypatch.setattr(ap, "fetch", _fetch)
    adapter = ap.APAdapter(SimpleNamespace(), SimpleNamespace(fetcher=None))
    with pytest.raises(HttpAdapterError) as e:
        adapter._post_json({"Query": "x"})
    assert (e.value.status, e.value.retry_after) == (403, "30")


def test_un_500_sigue_reintentandose_y_un_429_no():
    assert runner._merece_reintento(HttpAdapterError("boom", status=500)) is True
    assert runner._merece_reintento(HttpAdapterError("rate", status=429)) is False
    assert runner._merece_reintento(HttpAdapterError("muro", status=403)) is False


# --- integración con el runner ---------------------------------------------


@pytest.fixture()
def bd(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Sesion = sessionmaker(bind=engine)

    @contextmanager
    def scope():
        session = Sesion()
        try:
            yield session
            session.commit()
        finally:
            session.close()

    with scope() as session:
        session.add(Search(id=1, name="a", agency="ap", kind="text", query="x"))
        session.add(Search(id=2, name="b", agency="ap", kind="text", query="y"))
        session.commit()

    monkeypatch.setattr(runner, "session_scope", scope)
    return engine


def test_una_busqueda_de_ap_bloqueada_no_vuelve_a_llamar_al_fetcher(bd, tmp_path, monkeypatch):
    monkeypatch.setattr(agency_backoff, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(runner, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    llamadas = {"search": 0}

    class _Adapter:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def search(self, **kwargs):
            llamadas["search"] += 1
            raise HttpAdapterError("AP search failed", status=429, retry_after="3600")

    monkeypatch.setattr(runner, "get_adapter", lambda agency, settings: _Adapter())

    primera = runner._run_search_locked(1, 100, runner._USE_CURSOR, None, avisa=False)
    segunda = runner._run_search_locked(2, 100, runner._USE_CURSOR, None, avisa=False)

    assert llamadas["search"] == 1  # la segunda ni abre el adaptador
    assert primera.status == "error" and "429" in primera.message
    assert primera.bloqueo_status == 429
    assert segunda.status == "error" and "retroceso" in segunda.message
    # La búsqueda saltada hereda el código del bloqueo anotado: el aviso del
    # lote sabe que fue un 429 y no lo trata como muro.
    assert segunda.bloqueo_status == 429
    assert re.search(r"hasta \d{2}:\d{2} \(hora local\)", segunda.message)


def test_un_403_al_bajar_una_ficha_corta_el_lote_y_bloquea_30_min(bd, tmp_path, monkeypatch):
    """Un 429/403 durante las fichas/descargas es el muro de la agencia: se
    anota el bloqueo y se corta el resto de las descargas de ese lote."""
    monkeypatch.setattr(agency_backoff, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(runner, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    descargas: list[str] = []

    class _Adapter:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def search(self, **kwargs):
            return [SimpleNamespace(external_id="a"), SimpleNamespace(external_id="b")]

    def _store(adapter, search_id, agency, raw):
        descargas.append(raw.external_id)
        raise HttpAdapterError("muro en la ficha", status=403)

    monkeypatch.setattr(runner, "get_adapter", lambda agency, settings: _Adapter())
    monkeypatch.setattr(runner, "_store_asset", _store)

    r = runner._run_search_locked(1, 100, runner._USE_CURSOR, None, avisa=False)

    assert descargas == ["a"]  # la segunda ni se intenta
    assert r.status == "error"
    assert "403" in r.message and "retroceso" in r.message
    assert r.bloqueo_status == 403
    ahora = datetime.now(timezone.utc)
    hasta = agency_backoff.blocked_until("ap", ahora)
    assert hasta is not None
    assert timedelta(minutes=29) < hasta - ahora <= timedelta(minutes=30, seconds=5)


def test_el_runner_reinicia_la_escalera_tras_vencer_el_bloqueo(bd, tmp_path, monkeypatch):
    """Una búsqueda buena tras vencer el bloqueo devuelve la agencia a nivel 0."""
    monkeypatch.setattr(agency_backoff, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(runner, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    # Bloqueo ya vencido: el runner no se salta la búsqueda.
    agency_backoff.register_block("ap", datetime.now(timezone.utc) - timedelta(hours=5), None)
    assert agency_backoff.blocked_until("ap", datetime.now(timezone.utc)) is None

    class _Adapter:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def search(self, **kwargs):
            return []

    monkeypatch.setattr(runner, "get_adapter", lambda agency, settings: _Adapter())

    r = runner._run_search_locked(1, 100, runner._USE_CURSOR, None, avisa=False)

    assert r.status == "ok"
    estado = json.loads((tmp_path / agency_backoff.ARCHIVO).read_text(encoding="utf-8"))
    assert estado["ap"]["level"] == 0


def test_reuters_no_toca_el_retroceso_por_agencia(tmp_path, monkeypatch):
    """Reuters va por navegador: no consulta ni anota el retroceso por agencia."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Sesion = sessionmaker(bind=engine)

    @contextmanager
    def scope():
        session = Sesion()
        try:
            yield session
            session.commit()
        finally:
            session.close()

    with scope() as session:
        session.add(Search(id=7, name="r", agency="reuters", kind="text", query="x"))
        session.commit()

    monkeypatch.setattr(runner, "session_scope", scope)
    monkeypatch.setattr(agency_backoff, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(runner, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))

    tocado: list[str] = []
    monkeypatch.setattr(agency_backoff, "register_block", lambda *a, **k: tocado.append("block"))
    monkeypatch.setattr(agency_backoff, "register_success", lambda *a, **k: tocado.append("success"))
    monkeypatch.setattr(agency_backoff, "blocked_until", lambda *a, **k: tocado.append("check"))

    class _Adapter:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def search(self, **kwargs):
            raise HttpAdapterError("muro", status=403)

    monkeypatch.setattr(runner, "get_adapter", lambda agency, settings: _Adapter())

    r = runner._run_search_locked(7, 100, runner._USE_CURSOR, None, avisa=False)

    assert r.status == "error"
    assert tocado == []  # ni consulta ni anota el retroceso


def test_el_codigo_del_bloqueo_queda_guardado(datos):
    """El 429 y el 403 no se tratan igual en el aviso: hay que recordar cuál fue."""
    agency_backoff.register_block("getty", AHORA, None, 429)
    assert agency_backoff.ultimo_status("getty") == 429

    agency_backoff.register_success("getty")
    assert agency_backoff.ultimo_status("getty") is None


def test_un_bloqueo_a_mitad_de_descargas_no_mueve_el_cursor(bd, tmp_path, monkeypatch):
    """15-12-2026: Getty bajó las 26 fotos más nuevas, dio 429 y el cursor
    saltó a la más nueva; las que faltaban quedaron detrás, perdidas."""
    monkeypatch.setattr(agency_backoff, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(runner, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    nueva = datetime(2026, 12, 14, 9, 55, tzinfo=timezone.utc)

    class _Adapter:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def search(self, **kwargs):
            return [
                SimpleNamespace(external_id="nueva", captured_at=nueva),
                SimpleNamespace(external_id="vieja", captured_at=nueva - timedelta(hours=3)),
            ]

    def _store(adapter, search_id, agency, raw):
        if raw.external_id == "vieja":
            raise HttpAdapterError("muro en la ficha", status=429)

    monkeypatch.setattr(runner, "get_adapter", lambda agency, settings: _Adapter())
    monkeypatch.setattr(runner, "_store_asset", _store)

    r = runner._run_search_locked(1, 100, runner._USE_CURSOR, None, avisa=False)

    assert r.status == "error" and r.new_assets == 1
    with runner.session_scope() as session:
        assert session.get(Search, 1).cursor is None
