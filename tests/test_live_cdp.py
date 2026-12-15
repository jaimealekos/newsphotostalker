"""Apertura de Chrome por CDP para el login asistido de Reuters.

Sin red, sin Chrome y sin Playwright de verdad: subprocess, el sondeo HTTP y
sync_playwright son dobles. Se vigila que con ``via_cdp`` el Chrome se arranque
tal cual (sin flags de automatización ni de GPU), se conecte al puerto elegido y
se recoja siempre; y que sin ``via_cdp`` todo siga como antes.
"""

from __future__ import annotations

import subprocess
import sys
import types

import pytest

from app.ingest import live_base
from app.ingest.live_base import LiveAdapter, LiveAdapterError


class _Proceso:
    """Proceso de Chrome de pega, con registro de cómo se le para."""

    def __init__(self, *, cuelga_al_parar: bool = False):
        self.returncode = None
        self.cuelga_al_parar = cuelga_al_parar
        self.terminados = 0
        self.matados = 0
        self.esperas: list[float | None] = []

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminados += 1
        if not self.cuelga_al_parar:
            self.returncode = 0

    def wait(self, timeout=None):
        self.esperas.append(timeout)
        if self.cuelga_al_parar:
            raise subprocess.TimeoutExpired("chrome", timeout)

    def kill(self):
        self.matados += 1
        self.returncode = -9


class _Contexto:
    """BrowserContext de pega, con páginas existentes o ninguna."""

    def __init__(self, paginas=(), nueva="PAGINA_NUEVA"):
        self.pages = list(paginas)
        self.nueva = nueva
        self.nuevas = 0
        self.timeout = None
        self.cerrado = 0

    def set_default_timeout(self, ms):
        self.timeout = ms

    def new_page(self):
        self.nuevas += 1
        return self.nueva

    def close(self):
        self.cerrado += 1


class _Respuesta:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Adaptador(LiveAdapter):
    """Concreta mínima: solo se prueba open/close, no search/download."""

    agency = "reuters"

    def search(self, **_):  # pragma: no cover - no se usa aquí
        return []

    def download(self, *_):  # pragma: no cover - no se usa aquí
        return None


def _settings(tmp_path):
    return types.SimpleNamespace(
        data_dir=tmp_path,
        playwright=types.SimpleNamespace(
            user_data_dir=str(tmp_path / "browser"),
            headless=True,
            timeout_ms=1234,
            executable_path="/opt/google/chrome/chrome",
        ),
    )


def _popen_de_pega(monkeypatch, **kw):
    lanzados: list[tuple[list, _Proceso, dict]] = []

    def popen(orden, **opciones):
        proceso = _Proceso(**kw)
        lanzados.append((orden, proceso, opciones))
        return proceso

    monkeypatch.setattr(live_base.subprocess, "Popen", popen)
    return lanzados


def _urlopen_de_pega(monkeypatch, respuestas):
    vistos: list[str] = []
    pendientes = list(respuestas)

    def urlopen(url, timeout=None):
        vistos.append(url)
        siguiente = pendientes.pop(0) if pendientes else OSError("sin respuesta")
        if isinstance(siguiente, Exception):
            raise siguiente
        return siguiente

    monkeypatch.setattr(live_base.urllib.request, "urlopen", urlopen)
    return vistos


def _instala_playwright(monkeypatch, chromium):
    import playwright.sync_api as psync

    registro = {"starts": 0, "stops": 0}

    def stop():
        registro["stops"] += 1

    pw = types.SimpleNamespace(chromium=chromium, stop=stop)

    def sync_playwright():
        registro["starts"] += 1
        return types.SimpleNamespace(start=lambda: pw)

    monkeypatch.setattr(psync, "sync_playwright", sync_playwright)
    return registro


def test_open_via_cdp_arranca_chrome_tal_cual_y_usa_la_pagina_existente(monkeypatch, tmp_path):
    lanzados = _popen_de_pega(monkeypatch)
    urls_http = _urlopen_de_pega(monkeypatch, [_Respuesta()])
    pagina_existente = object()
    contexto = _Contexto(paginas=[pagina_existente])
    conexiones: list[str] = []

    class _Chromium:
        def connect_over_cdp(self, url):
            conexiones.append(url)
            return types.SimpleNamespace(contexts=[contexto])

    registro = _instala_playwright(monkeypatch, _Chromium())
    ad = _Adaptador(_settings(tmp_path), None)
    ad.via_cdp = True

    ad.open()

    assert len(lanzados) == 1
    orden, proceso, opciones = lanzados[0]
    puerto = int(
        next(a for a in orden if a.startswith("--remote-debugging-port=")).split("=", 1)[1]
    )
    esperado = [
        "/opt/google/chrome/chrome",
        f"--user-data-dir={tmp_path / 'browser' / 'reuters'}",
        f"--remote-debugging-port={puerto}",
        "--remote-debugging-address=127.0.0.1",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if sys.platform.startswith("linux"):
        esperado.append("--no-sandbox")
    esperado += ["--lang=es-ES", "--window-size=1440,900", "about:blank"]
    assert orden == esperado
    assert not any("disable-blink-features" in a for a in orden)
    assert not any("gpu" in a or "automation" in a.lower() for a in orden)
    assert opciones["stdout"] is subprocess.DEVNULL
    assert opciones["stderr"] is subprocess.DEVNULL
    assert urls_http == [f"http://127.0.0.1:{puerto}/json/version"]
    assert conexiones == [f"http://127.0.0.1:{puerto}"]
    assert ad._page is pagina_existente
    assert contexto.nuevas == 0
    assert contexto.timeout == 1234
    assert registro["starts"] == 1

    ad.close()
    assert proceso.terminados == 1
    assert contexto.cerrado == 1
    assert registro["stops"] == 1


def test_open_via_cdp_crea_pagina_si_el_contexto_no_tiene_ninguna(monkeypatch, tmp_path):
    _popen_de_pega(monkeypatch)
    _urlopen_de_pega(monkeypatch, [_Respuesta()])
    contexto = _Contexto(paginas=[], nueva="PAGINA_NUEVA")

    class _Chromium:
        def connect_over_cdp(self, url):
            return types.SimpleNamespace(contexts=[contexto])

    _instala_playwright(monkeypatch, _Chromium())
    ad = _Adaptador(_settings(tmp_path), None)
    ad.via_cdp = True

    ad.open()

    assert ad._page == "PAGINA_NUEVA"
    assert contexto.nuevas == 1
    ad.close()


def test_open_via_cdp_si_el_puerto_no_responde_falla_y_termina_el_proceso(monkeypatch, tmp_path):
    lanzados = _popen_de_pega(monkeypatch)
    _urlopen_de_pega(monkeypatch, [OSError("connection refused")])
    monkeypatch.setattr(live_base, "ESPERA_CDP_S", 0)
    registro = _instala_playwright(monkeypatch, object())
    ad = _Adaptador(_settings(tmp_path), None)
    ad.via_cdp = True

    with pytest.raises(LiveAdapterError, match="puerto de depuración"):
        ad.open()

    proceso = lanzados[0][1]
    assert proceso.terminados == 1
    assert ad._cdp_proc is None
    assert ad._pw is None and ad._context is None and ad._page is None
    assert registro["starts"] == 0  # ni siquiera se arranca Playwright


def test_close_termina_el_proceso_y_es_idempotente(tmp_path):
    ad = _Adaptador(_settings(tmp_path), None)
    proceso = _Proceso()
    paradas: list[int] = []
    ad._cdp_proc = proceso
    ad._pw = types.SimpleNamespace(stop=lambda: paradas.append(1))

    ad.close()
    ad.close()  # la segunda no lanza ni repite

    assert proceso.terminados == 1
    assert proceso.matados == 0
    assert proceso.esperas == [live_base.ESPERA_CIERRE_CDP_S]
    assert paradas == [1]
    assert ad._cdp_proc is None


def test_close_mata_el_chrome_si_no_termina_en_5_s(tmp_path):
    ad = _Adaptador(_settings(tmp_path), None)
    proceso = _Proceso(cuelga_al_parar=True)
    ad._cdp_proc = proceso

    ad.close()

    assert proceso.terminados == 1
    assert proceso.matados == 1
    assert proceso.esperas == [live_base.ESPERA_CIERRE_CDP_S]


def test_sin_via_cdp_sigue_lanzando_el_contexto_con_playwright(monkeypatch, tmp_path):
    def no_popen(*_a, **_k):
        raise AssertionError("sin via_cdp no se arranca Chrome por subprocess")

    monkeypatch.setattr(live_base.subprocess, "Popen", no_popen)
    contexto = _Contexto(paginas=["IGNORADA"], nueva="PAGINA_NUEVA")
    lanzamientos: list[dict] = []

    class _Chromium:
        def launch_persistent_context(self, **launch):
            lanzamientos.append(launch)
            return contexto

    registro = _instala_playwright(monkeypatch, _Chromium())
    ad = _Adaptador(_settings(tmp_path), None)

    assert ad.via_cdp is False
    ad.open()

    assert len(lanzamientos) == 1
    assert lanzamientos[0]["user_data_dir"] == str(tmp_path / "browser" / "reuters")
    assert lanzamientos[0]["executable_path"] == "/opt/google/chrome/chrome"
    assert ad._page == "PAGINA_NUEVA"
    assert contexto.timeout == 1234
    assert registro["starts"] == 1
    ad.close()


def test_abre_adaptador_del_asistido_activa_via_cdp(monkeypatch):
    from app.ingest import reuters as reuters_mod
    from app.ingest import reuters_asistido

    abiertos: list[object] = []
    monkeypatch.setattr(
        reuters_mod.ReutersAdapter, "open", lambda self: abiertos.append(self)
    )
    settings = types.SimpleNamespace(credentials_for=lambda agencia: "CRED")

    ad = reuters_asistido._abre_adaptador(settings)

    assert ad.via_cdp is True
    assert ad.show_window is True
    assert ad.requires_login is False
    assert abiertos == [ad]
