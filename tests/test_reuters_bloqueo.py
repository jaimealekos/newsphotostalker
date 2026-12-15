"""Pausa de Reuters cuando DataDome bloquea la IP del servidor.

Visto el 31-10-2026: «El acceso está restringido temporalmente». No
es un captcha, nadie puede pasarlo y cada visita puede alargarlo. Lo que se
vigila: la detección (``t=bv`` sí, ``t=fe`` no), la pausa en disco (se abre una
vez, avisa una vez, caduca sola), y que el keep-alive, las búsquedas y el login
asistido dejen de tocar Reuters mientras dure, sin mandarlo por el camino del
captcha ni del aviso de «agencia caída». Sin red ni navegador.
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import AgencyCredentials
from app.database import Base
from app.ingest import keepalive, reuters_asistido as asistido, reuters_bloqueo, runner
from app.ingest.live_base import BloqueoIpError, LiveAdapter
from app.ingest.reuters import ReutersAdapter
from app.models import Search

URL_BV = "https://geo.captcha-delivery.com/interstitial/?initialCid=x&t=bv&s=1"
URL_FE = "https://geo.captcha-delivery.com/captcha/?initialCid=x&t=fe&s=1"
URL_REUTERS = "https://www.reutersconnect.com/all"


# --- piezas de pega -------------------------------------------------------


class _Marco:
    """Marco de Playwright de pega; ``revienta`` hace fallar la lectura de la URL y del texto."""

    def __init__(self, url=URL_REUTERS, texto="", revienta=False):
        self._url = url
        self._texto = texto
        self._revienta = revienta

    @property
    def url(self):
        if self._revienta:
            raise RuntimeError("marco desvinculado")
        return self._url

    def inner_text(self, selector, **kw):
        if self._revienta:
            raise RuntimeError("marco desvinculado")
        return self._texto


def _adaptador(tmp_path, marcos, *, horas=24):
    """ReutersAdapter sin navegador, con esos marcos en la página."""
    ad = ReutersAdapter.__new__(ReutersAdapter)
    ad._page = SimpleNamespace(
        frames=marcos,
        main_frame=marcos[0] if marcos else None,
        url=URL_REUTERS,
        goto=lambda *a, **k: None,
        wait_for_timeout=lambda *a, **k: None,
        wait_for_selector=_sin_tarjetas,
        content=lambda: "",
        title=lambda: "",
        query_selector_all=lambda s: [],
        inner_text=lambda *a, **k: "",
    )
    ad.settings = _settings(tmp_path, horas=horas)
    return ad


def _sin_tarjetas(*a, **k):
    raise TimeoutError("Page.wait_for_selector: Timeout 45000ms exceeded")


def _settings(tmp_path, *, horas=24):
    return SimpleNamespace(
        data_dir=tmp_path,
        reuters_bloqueo_pausa_horas=horas,
        reuters_autologin=False,
        reuters_keepalive_minutes=60,
        reuters_asistido_minutos=15,
        playwright=SimpleNamespace(timeout_ms=1000),
        credentials_for=lambda agencia: AgencyCredentials(username="u", password="p"),
        novnc_url=None,
        panel_url=None,
    )


@pytest.fixture()
def avisos(monkeypatch):
    """Captura los avisos sueltos de reuters_bloqueo."""
    capturados: list[tuple] = []
    monkeypatch.setattr(
        reuters_bloqueo.alerts, "informa", lambda s, asunto, cuerpo: capturados.append((asunto, cuerpo))
    )
    return capturados


def _escribe_pausa(tmp_path, *, horas_desde_ahora):
    """Deja una pausa en disco que acaba dentro de ``horas_desde_ahora`` horas."""
    hasta = datetime.now(timezone.utc) + timedelta(hours=horas_desde_ahora)
    (tmp_path / "reuters_bloqueo.json").write_text(
        json.dumps({
            "desde": (hasta - timedelta(hours=24)).isoformat(),
            "hasta": hasta.isoformat(),
            "donde": "prueba",
        }),
        encoding="utf-8",
    )
    return hasta


# --- bloqueo_ip -------------------------------------------------------------


def test_un_marco_con_t_bv_es_bloqueo(tmp_path):
    assert _adaptador(tmp_path, [_Marco(), _Marco(URL_BV)]).bloqueo_ip() is True


def test_un_marco_con_t_fe_es_el_captcha_y_no_cuenta(tmp_path):
    assert _adaptador(tmp_path, [_Marco(), _Marco(URL_FE)]).bloqueo_ip() is False


@pytest.mark.parametrize(
    "texto",
    ["El acceso está RESTRINGIDO temporalmente", "Access is Temporarily Restricted"],
)
def test_el_texto_de_un_marco_es_bloqueo(tmp_path, texto):
    assert _adaptador(tmp_path, [_Marco(), _Marco(texto=texto)]).bloqueo_ip() is True


def test_una_pagina_normal_no_es_bloqueo(tmp_path):
    assert _adaptador(tmp_path, [_Marco(texto="Reuters Connect: fotos")]).bloqueo_ip() is False


def test_el_texto_en_una_pagina_larga_no_es_bloqueo(tmp_path):
    """Una página normal larga que menciona las palabras no pausa Reuters."""
    texto = "pie de foto " * 400 + "access temporarily restricted"
    assert _adaptador(tmp_path, [_Marco(texto=texto)]).bloqueo_ip() is False


TEXTO_LOGIN = "Sign into Reuters Connect. Company email. Forgot password? " * 10
TEXTO_MURO = "Access is temporarily restricted. We detected unusual activity (IP 1.2.3.4)"


def test_un_marco_t_bv_sobre_el_login_servido_no_es_bloqueo(tmp_path):
    """15-12-2026: el login de Reuters incrusta un marco t=bv con el texto del
    muro sobre su formulario, también desde una IP limpia. No es la IP."""
    marcos = [_Marco(texto=TEXTO_LOGIN), _Marco(URL_BV, texto=TEXTO_MURO)]
    assert _adaptador(tmp_path, marcos).bloqueo_ip() is False


def test_la_pagina_principal_con_el_texto_del_muro_es_bloqueo(tmp_path):
    assert _adaptador(tmp_path, [_Marco(texto=TEXTO_MURO)]).bloqueo_ip() is True


def test_la_pagina_principal_en_captcha_delivery_con_t_bv_es_bloqueo(tmp_path):
    assert _adaptador(tmp_path, [_Marco(URL_BV, texto=TEXTO_LOGIN)]).bloqueo_ip() is True


def test_un_marco_que_lanza_excepcion_no_cuenta_y_se_pasa_al_siguiente(tmp_path):
    ad = _adaptador(tmp_path, [_Marco(revienta=True), _Marco(URL_BV)])
    assert ad.bloqueo_ip() is True
    assert _adaptador(tmp_path, [_Marco(revienta=True)]).bloqueo_ip() is False


# --- anota / activo ---------------------------------------------------------


def test_anota_abre_la_pausa_y_avisa_una_vez(tmp_path, avisos):
    settings = _settings(tmp_path, horas=24)

    assert reuters_bloqueo.activo(settings) is None
    assert reuters_bloqueo.anota(settings, "keep-alive") is True

    hasta = reuters_bloqueo.activo(settings)
    assert hasta is not None
    assert timedelta(hours=23, minutes=59) < hasta - datetime.now(timezone.utc) <= timedelta(hours=24)
    dato = json.loads((tmp_path / "reuters_bloqueo.json").read_text(encoding="utf-8"))
    assert set(dato) == {"desde", "hasta", "donde"} and dato["donde"] == "keep-alive"
    assert len(avisos) == 1
    asunto, cuerpo = avisos[0]
    assert asunto == "[newsphotostalker] Reuters ha bloqueado la IP del servidor"
    assert "no es un captcha" in cuerpo.lower() and "keep-alive" in cuerpo


def test_la_segunda_llamada_no_alarga_la_pausa_ni_vuelve_a_avisar(tmp_path, avisos):
    settings = _settings(tmp_path)
    reuters_bloqueo.anota(settings, "keep-alive")
    primera = reuters_bloqueo.activo(settings)

    assert reuters_bloqueo.anota(settings, "búsqueda") is False

    assert reuters_bloqueo.activo(settings) == primera
    assert len(avisos) == 1


def test_la_pausa_respeta_las_horas_configuradas(tmp_path, avisos):
    reuters_bloqueo.anota(_settings(tmp_path, horas=3), "keep-alive")
    resto = reuters_bloqueo.activo(_settings(tmp_path)) - datetime.now(timezone.utc)
    assert timedelta(hours=2, minutes=59) < resto <= timedelta(hours=3)


def test_la_pausa_caduca_sola_y_se_puede_abrir_otra(tmp_path, avisos):
    settings = _settings(tmp_path)
    _escribe_pausa(tmp_path, horas_desde_ahora=-1)

    assert reuters_bloqueo.activo(settings) is None
    assert reuters_bloqueo.anota(settings, "búsqueda") is True
    assert len(avisos) == 1


def test_un_fichero_ilegible_cuenta_como_pausa_activa(tmp_path, avisos, caplog):
    settings = _settings(tmp_path)
    (tmp_path / "reuters_bloqueo.json").write_text("{esto no es json", encoding="utf-8")

    hasta = reuters_bloqueo.activo(settings)

    assert hasta is not None and hasta > datetime.now(timezone.utc) + timedelta(hours=23)
    assert "ilegible" in caplog.text
    assert reuters_bloqueo.anota(settings, "keep-alive") is False  # ni la pisa ni avisa
    assert avisos == []


def test_un_fichero_ilegible_viejo_ya_no_cuenta(tmp_path):
    ruta = tmp_path / "reuters_bloqueo.json"
    ruta.write_text("basura", encoding="utf-8")
    antiguo = (datetime.now(timezone.utc) - timedelta(hours=25)).timestamp()
    os.utime(ruta, (antiguo, antiguo))

    assert reuters_bloqueo.activo(_settings(tmp_path)) is None


def test_la_escritura_es_utf8_y_no_deja_temporales(tmp_path, avisos):
    reuters_bloqueo.anota(_settings(tmp_path), "búsqueda")
    assert "búsqueda" in (tmp_path / "reuters_bloqueo.json").read_text(encoding="utf-8")
    assert [p.name for p in tmp_path.iterdir()] == ["reuters_bloqueo.json"]


def test_si_no_se_puede_escribir_no_avisa_y_lo_dice_en_el_log(tmp_path, avisos, caplog):
    estorbo = tmp_path / "ocupado"
    estorbo.write_text("soy un fichero, no una carpeta")

    assert reuters_bloqueo.anota(_settings(estorbo), "keep-alive") is False

    assert avisos == []
    assert "no se pudo anotar la pausa" in caplog.text


# --- configuración ----------------------------------------------------------


def test_la_configuracion_valida_las_horas_de_pausa():
    from app.config import _bloqueo_pausa_horas

    assert _bloqueo_pausa_horas(None) == 24
    assert _bloqueo_pausa_horas(1) == 1
    for malo in (0, -3, "24", 2.5, True):
        with pytest.raises(ValueError, match="reuters_bloqueo_pausa_horas"):
            _bloqueo_pausa_horas(malo)


def test_el_valor_por_defecto_de_settings_son_24_horas():
    from app.config import Settings

    assert Settings().reuters_bloqueo_pausa_horas == 24


# --- keep-alive -------------------------------------------------------------


def _engancha_keepalive(monkeypatch, tmp_path):
    """Keep-alive con sesión guardada y ReutersAdapter sustituido: devuelve lo observable."""
    visto = SimpleNamespace(adaptadores=[], senales=[], vigilas=[], login=[])
    settings = _settings(tmp_path)
    cred = SimpleNamespace(enabled=True)
    settings.credentials_for = lambda agencia: cred
    monkeypatch.setattr(keepalive, "get_settings", lambda: settings)
    monkeypatch.setattr(keepalive, "hay_sesion_guardada", lambda s: True)
    monkeypatch.setattr(
        "app.ingest.live_base.en_hilo_sin_bucle", lambda f, *a, **k: f(*a, **k)
    )
    monkeypatch.setattr(keepalive, "marca_senal", lambda s, motivo="ok": visto.senales.append(motivo))
    monkeypatch.setattr(
        keepalive.alerts, "vigila", lambda s, c, ok, asunto, msg: visto.vigilas.append((c, ok))
    )
    monkeypatch.setattr(
        keepalive.reuters_autologin, "intenta_login", lambda s, a: visto.login.append(1)
    )
    return visto, settings


class _AdaptadorConBloqueo:
    """Adaptador de pega del keep-alive que ve el bloqueo nada más cargar la home."""

    def __init__(self, visto):
        visto.adaptadores.append(self)
        self.requires_login = True
        self.abierto = False
        self.buscado = False
        self.cerrado = False
        self.page = SimpleNamespace(
            goto=lambda *a, **k: None,
            wait_for_timeout=lambda *a, **k: None,
            context=SimpleNamespace(cookies=lambda: []),
        )

    def open(self):
        self.abierto = True

    def bloqueo_ip(self):
        return True

    def estado_sesion(self):
        raise AssertionError("con el bloqueo a la vista no se clasifica la sesión")

    def search(self, **kw):
        self.buscado = True

    def close(self):
        self.cerrado = True


def test_keepalive_con_pausa_activa_no_abre_el_navegador(tmp_path, monkeypatch, avisos):
    visto, settings = _engancha_keepalive(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "app.ingest.reuters.ReutersAdapter", lambda s, c: _AdaptadorConBloqueo(visto)
    )
    _escribe_pausa(tmp_path, horas_desde_ahora=5)

    keepalive.keepalive_reuters()

    assert visto.adaptadores == []                      # ni se construyó el adaptador
    assert visto.senales == ["pausa por bloqueo de IP"]  # pero dejó señal
    assert visto.vigilas == [] and avisos == []         # y sin avisar de nada


def test_keepalive_que_ve_el_bloqueo_anota_y_sale_sin_sospecha_ni_login(
    tmp_path, monkeypatch, avisos
):
    visto, settings = _engancha_keepalive(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "app.ingest.reuters.ReutersAdapter", lambda s, c: _AdaptadorConBloqueo(visto)
    )

    keepalive.keepalive_reuters()

    ad = visto.adaptadores[0]
    assert ad.cerrado and not ad.buscado
    assert reuters_bloqueo.activo(settings) is not None
    assert len(avisos) == 1 and "bloqueado la IP" in avisos[0][0]
    assert visto.vigilas == []                  # ni aviso de sesión caducada
    assert visto.login == []                    # ni login automático
    assert not (tmp_path / "reuters_sospecha.json").exists()   # ni sospecha
    assert visto.senales == ["bloqueo de IP"]


# --- búsquedas --------------------------------------------------------------


def test_open_con_pausa_activa_lanza_bloqueo_sin_abrir_el_navegador(tmp_path, monkeypatch):
    abiertos: list[int] = []
    monkeypatch.setattr(LiveAdapter, "open", lambda self: abiertos.append(1))
    ad = _adaptador(tmp_path, [])
    _escribe_pausa(tmp_path, horas_desde_ahora=5)

    with pytest.raises(BloqueoIpError, match="espera hasta"):
        ad.open()
    assert abiertos == []

    (tmp_path / "reuters_bloqueo.json").unlink()
    ad.open()                                    # sin pausa, abre con normalidad
    assert abiertos == [1]


def test_busqueda_que_ve_el_bloqueo_anota_y_lanza_bloqueo(tmp_path, avisos):
    ad = _adaptador(tmp_path, [_Marco(URL_BV)])

    with pytest.raises(BloqueoIpError, match="espera hasta"):
        ad.search(kind="text", query="x", since=None, limit=1)

    assert reuters_bloqueo.activo(ad.settings) is not None
    assert len(avisos) == 1
    assert BloqueoIpError.reintentable is False


@pytest.fixture()
def bd(monkeypatch, tmp_path):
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
        session.add(Search(id=1, name="a", agency="reuters", kind="text", query="x"))
    monkeypatch.setattr(runner, "session_scope", scope)
    monkeypatch.setattr(runner, "get_settings", lambda: _settings(tmp_path))
    return engine


def test_run_con_pausa_activa_no_abre_el_navegador_y_no_avisa_de_agencia_caida(
    bd, tmp_path, monkeypatch
):
    abiertos: list[int] = []
    monkeypatch.setattr(LiveAdapter, "open", lambda self: abiertos.append(1))
    monkeypatch.setattr(runner.time, "sleep", lambda s: None)
    monkeypatch.setattr(
        runner, "get_adapter", lambda agency, settings: ReutersAdapter(settings, SimpleNamespace())
    )
    caidas: list[tuple] = []
    monkeypatch.setattr(runner.alerts, "record_run", lambda *a, **k: caidas.append(a))
    _escribe_pausa(tmp_path, horas_desde_ahora=5)

    # Camino de una búsqueda suelta (avisa=True): el que avisa por sí mismo.
    suelta = runner._run_search_locked(1, 100, runner._USE_CURSOR, None, avisa=True)
    # Camino del lote: el veredicto por agencia.
    runner._avisa_del_lote([("reuters", suelta)])

    assert abiertos == []
    assert suelta.status == "error" and suelta.bloqueo_ip is True
    assert "BloqueoIpError" in suelta.message and "espera hasta" in suelta.message
    assert caidas == []


def test_un_fallo_normal_de_reuters_si_sigue_avisando(bd, tmp_path, monkeypatch):
    """El freno es solo del bloqueo: una avería cualquiera sigue disparando el aviso."""
    monkeypatch.setattr(runner.time, "sleep", lambda s: None)
    caidas: list[tuple] = []
    monkeypatch.setattr(runner.alerts, "record_run", lambda *a, **k: caidas.append(a))
    fallo = runner.RunResult(1, "error", message="RuntimeError: no result cards")

    runner._avisa_de_un_run(_settings(tmp_path), "reuters", fallo)
    runner._avisa_del_lote([("reuters", fallo)])

    assert len(caidas) == 2


# --- login asistido ---------------------------------------------------------


class _PaginaAsistido:
    def __init__(self):
        self.url = "https://www.reutersconnect.com/login"
        self.sondeos = 0

    def goto(self, *a, **k):
        pass

    def wait_for_timeout(self, ms):
        if ms == asistido.SONDEO_MS:
            self.sondeos += 1

    def content(self):
        return "<iframe src='https://geo.captcha-delivery.com/interstitial/'>"

    def query_selector(self, selector):
        return None


class _AdaptadorAsistido:
    def __init__(self):
        self.page = _PaginaAsistido()
        self.cerrado = False

    def bloqueo_ip(self):
        return True

    def estado_sesion(self):
        return "caida"

    def close(self):
        self.cerrado = True


@pytest.fixture()
def entorno_asistido(monkeypatch):
    lanzados: list[tuple] = []
    reloj = {"t": 0.0}
    monkeypatch.setattr(asistido, "_ESTADO", asistido.Estado())
    monkeypatch.setattr(asistido, "_CLAVE_VNC", None)
    monkeypatch.setattr(asistido, "_ahora", lambda: reloj["t"])
    monkeypatch.setattr(asistido, "_arranca_vnc", lambda clave: asistido._Vnc())
    monkeypatch.setattr(asistido, "_para_vnc", lambda vnc: None)
    monkeypatch.setattr(asistido.threading, "Thread", lambda **kw: lanzados.append(kw) or None)
    return SimpleNamespace(lanzados=lanzados, reloj=reloj)


def test_asistido_con_pausa_activa_no_arranca_nada(tmp_path, entorno_asistido):
    _escribe_pausa(tmp_path, horas_desde_ahora=5)

    estado = asistido.arranca(_settings(tmp_path))

    assert entorno_asistido.lanzados == []
    assert estado["activo"] is False
    assert estado["mensaje"].startswith("Reuters ha bloqueado la IP; espera hasta ")


def test_asistido_que_ve_el_bloqueo_a_mitad_anota_y_acaba_enseguida(
    tmp_path, monkeypatch, entorno_asistido, avisos
):
    adaptador = _AdaptadorAsistido()
    monkeypatch.setattr(asistido, "_abre_adaptador", lambda settings: adaptador)
    settings = _settings(tmp_path)

    asistido._flujo(settings)

    estado = asistido.estado()
    assert estado["fase"] == "error"
    assert estado["mensaje"].startswith("Reuters ha bloqueado la IP; espera hasta ")
    assert adaptador.page.sondeos == 0                # sin esperar al límite
    assert adaptador.cerrado
    assert reuters_bloqueo.activo(settings) is not None
    assert len(avisos) == 1
    assert "captcha" not in estado["mensaje"].lower()  # no se trató como captcha
