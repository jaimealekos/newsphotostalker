"""Login asistido de Reuters: un enlace, el humano resuelve el captcha.

Sin red, sin Chrome y sin x11vnc: la página, el adaptador, el reloj y los
procesos de VNC son de pega. Lo que se vigila son los frenos: ni una tecla con
el captcha a la vista, la contraseña una sola vez y nunca con el estado bloqueado,
un solo flujo, VNC parado pase lo que pase y ningún secreto en logs ni estado.
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.config import AgencyCredentials
from app.ingest import keepalive, reuters_asistido as asistido, reuters_autologin
from app.ingest.reuters_asistido import _Vnc
from app.ingest.runner import _RUN_LOCK

USUARIO = "lector@ejemplo.org"
CLAVE = "S3cr3to-Muy-Raro"
MINUTOS = 15
URL_DENTRO = "https://www.reutersconnect.com/all"


# --- piezas de pega -----------------------------------------------------------


class _Reloj:
    """Reloj falso: solo avanza cuando la página «espera»."""

    def __init__(self):
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


class _Pagina:
    """Página de Reuters de pega con un guion: ``guion[n]`` se ejecuta en el
    n-ésimo sondeo y hace lo que haría el humano (resolver el captcha, teclear)."""

    def __init__(self, reloj, *, captcha=False, captcha_tras_usuario=False, clave_vale=True, guion=None):
        self.reloj = reloj
        self.url = "https://www.reutersconnect.com/login"
        self.captcha = captcha
        self.captcha_tras_usuario = captcha_tras_usuario
        self.clave_vale = clave_vale
        self.paso = "usuario"           # usuario -> clave -> dentro
        self.guion = guion or {}
        self.sondeos = 0
        self.teclas: list[tuple[str, str]] = []           # (selector, valor)
        self.captcha_al_teclear: list[bool] = []
        self.falla_al_teclear_clave = False

    def goto(self, url, **kw):
        pass

    def wait_for_timeout(self, ms):
        if ms == asistido.SONDEO_MS:
            self.sondeos += 1
            self.reloj.t += ms / 1000
            accion = self.guion.get(self.sondeos)
            if accion:
                accion(self)

    def content(self):
        return "<iframe src='https://geo.captcha-delivery.com/captcha/'>" if self.captcha else "<html></html>"

    def query_selector(self, selector):
        if selector == reuters_autologin.SEL_RECHAZAR_COOKIES:
            return None
        if self.paso == "usuario" and reuters_autologin.SEL_USUARIO in selector:
            return object()
        if self.paso == "clave" and selector == reuters_autologin.SEL_CLAVE:
            return object()
        return None

    def fill(self, selector, valor):
        self.captcha_al_teclear.append(self.captcha)
        if selector == reuters_autologin.SEL_CLAVE and self.falla_al_teclear_clave:
            raise RuntimeError(f"fallo simulado tecleando {valor}")
        self.teclas.append((selector, valor))

    def click(self, selector):
        if "signIn" in selector:
            self.paso = "clave"
            if self.captcha_tras_usuario:
                self.captcha = True

    def press(self, selector, tecla):
        if self.clave_vale:
            self.paso = "dentro"
            self.url = URL_DENTRO

    def wait_for_selector(self, selector, **kw):
        pass

    @property
    def tecleado(self) -> list[str]:
        return [valor for _, valor in self.teclas]


class _Adaptador:
    def __init__(self, pagina):
        self.page = pagina
        self.cerrado = False

    def estado_sesion(self):
        return "caida" if "/login" in self.page.url else "viva"

    def bloqueo_ip(self):
        return False


    def close(self):
        self.cerrado = True


def _humano_entra(pagina):
    pagina.captcha = False
    pagina.paso = "dentro"
    pagina.url = URL_DENTRO


def _resuelve_captcha(pagina):
    pagina.captcha = False


def _settings(tmp_path, *, usuario=USUARIO, clave=CLAVE, minutos=MINUTOS):
    return SimpleNamespace(
        data_dir=tmp_path,
        reuters_autologin=False,
        reuters_asistido_minutos=minutos,
        playwright=SimpleNamespace(timeout_ms=1000),
        credentials_for=lambda agencia: AgencyCredentials(username=usuario, password=clave),
        novnc_url=None,
        panel_url=None,
    )


class _Entorno:
    """Todo lo que el flujo toca fuera de la página, ya sustituido y observable."""

    def __init__(self):
        self.reloj = _Reloj()
        self.pagina: _Pagina | None = None
        self.adaptador: _Adaptador | None = None
        self.claves_vnc: list[str] = []
        self.arranques_vnc = 0
        self.paradas_vnc = 0
        self.lock_en_open: list[bool] = []
        self.avisos: list[tuple] = []
        self.vigilas: list[tuple] = []
        self.fases: list[str] = []
        self.falla_open: Exception | None = None

    def pagina_nueva(self, **kw) -> _Pagina:
        self.pagina = _Pagina(self.reloj, **kw)
        self.adaptador = _Adaptador(self.pagina)
        return self.pagina


@pytest.fixture()
def entorno(monkeypatch):
    env = _Entorno()
    monkeypatch.setattr(asistido, "_ESTADO", asistido.Estado())
    monkeypatch.setattr(asistido, "_CLAVE_VNC", None)
    monkeypatch.setattr(asistido, "_ahora", env.reloj)

    def arranca_vnc(clave):
        env.arranques_vnc += 1
        env.claves_vnc.append(clave)
        return _Vnc()

    def para_vnc(vnc):
        env.paradas_vnc += 1

    def abre(settings):
        env.lock_en_open.append(_RUN_LOCK.locked())
        if env.falla_open is not None:
            raise env.falla_open
        return env.adaptador

    original_pone = asistido._pone

    def pone(fase, mensaje, **kw):
        env.fases.append(fase)
        original_pone(fase, mensaje, **kw)

    monkeypatch.setattr(asistido, "_arranca_vnc", arranca_vnc)
    monkeypatch.setattr(asistido, "_para_vnc", para_vnc)
    monkeypatch.setattr(asistido, "_abre_adaptador", abre)
    monkeypatch.setattr(asistido, "_pone", pone)
    monkeypatch.setattr(
        asistido.alerts, "informa", lambda s, asunto, cuerpo: env.avisos.append((asunto, cuerpo))
    )
    monkeypatch.setattr(
        asistido.alerts, "vigila", lambda s, clave, ok, asunto, cuerpo: env.vigilas.append((clave, ok))
    )
    assert not _RUN_LOCK.locked()
    yield env
    assert not _RUN_LOCK.locked(), "el flujo dejó el lock de los runs tomado"


def _escribe_autologin(tmp_path, resultado):
    (tmp_path / "reuters_autologin.json").write_text(
        json.dumps(
            {
                "ultimo_intento": (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat(),
                "resultado": resultado,
                "detalle": "",
            }
        )
    )


# --- 1. captcha: no se teclea nada --------------------------------------------


def test_con_el_captcha_siempre_a_la_vista_no_teclea_y_caduca(tmp_path, entorno):
    pagina = entorno.pagina_nueva(captcha=True)

    asistido._flujo(_settings(tmp_path))

    assert pagina.teclas == []
    estado = asistido.estado()
    assert estado["fase"] == "caducado"
    assert "vuelve a abrir el enlace" in estado["mensaje"]
    assert entorno.paradas_vnc == 1
    assert entorno.adaptador.cerrado
    assert entorno.avisos == []
    assert keepalive.dias_desde_login_humano(_settings(tmp_path)) is None


def test_resuelto_el_captcha_teclea_usuario_y_luego_clave(tmp_path, entorno):
    pagina = entorno.pagina_nueva(captcha=True, guion={3: _resuelve_captcha})

    asistido._flujo(_settings(tmp_path))

    assert pagina.tecleado == [USUARIO, CLAVE]
    assert pagina.captcha_al_teclear == [False, False]
    assert asistido.estado()["fase"] == "ok"
    assert "captcha" in entorno.fases


def test_si_el_captcha_vuelve_tras_el_usuario_espera_antes_de_la_clave(tmp_path, entorno):
    pagina = entorno.pagina_nueva(captcha_tras_usuario=True, guion={4: _resuelve_captcha})

    asistido._flujo(_settings(tmp_path))

    assert pagina.tecleado == [USUARIO, CLAVE]
    assert pagina.captcha_al_teclear == [False, False]
    assert pagina.sondeos >= 4          # la clave esperó al sondeo en que se resolvió


# --- 2. éxito ---------------------------------------------------------------------


def test_con_exito_marca_login_humano_rearma_el_canal_y_avisa(tmp_path, entorno):
    settings = _settings(tmp_path)
    (tmp_path / "reuters_sesion.json").write_text(
        json.dumps(
            {"ultimo_login_humano": (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()}
        )
    )
    entorno.pagina_nueva()

    asistido._flujo(settings)

    dato = json.loads((tmp_path / "reuters_sesion.json").read_text())
    assert dato["via"] == "login asistido"
    assert (keepalive.CLAVE_SESION, True) in entorno.vigilas
    (asunto, cuerpo), = entorno.avisos
    assert "sesión de Reuters rehecha" in asunto
    assert "2.0 días" in cuerpo
    assert asistido.estado()["fase"] == "ok"


def test_el_humano_puede_teclearlo_todo_y_vale(tmp_path, entorno):
    pagina = entorno.pagina_nueva(captcha=True, guion={2: _humano_entra})

    asistido._flujo(_settings(tmp_path))

    assert pagina.teclas == []
    assert asistido.estado()["fase"] == "ok"
    assert len(entorno.avisos) == 1


# --- 3. la contraseña: bloqueada y una sola vez ------------------------------------


@pytest.mark.parametrize("resultado", ["fallo", "en_curso", "clave_enviada"])
def test_con_el_estado_bloqueado_solo_rellena_el_usuario(tmp_path, entorno, resultado):
    _escribe_autologin(tmp_path, resultado)
    pagina = entorno.pagina_nueva(guion={5: _humano_entra})

    asistido._flujo(_settings(tmp_path))

    assert pagina.tecleado == [USUARIO]
    assert "manual" in entorno.fases
    assert asistido.estado()["fase"] == "ok"      # el humano la tecleó y entró


def test_un_login_humano_posterior_desbloquea_la_clave(tmp_path, entorno):
    _escribe_autologin(tmp_path, "fallo")
    keepalive.marca_login_humano(_settings(tmp_path))
    pagina = entorno.pagina_nueva()

    asistido._flujo(_settings(tmp_path))

    assert pagina.tecleado == [USUARIO, CLAVE]


def test_la_clave_se_envia_como_mucho_una_vez_por_flujo(tmp_path, entorno):
    pagina = entorno.pagina_nueva(clave_vale=False)

    asistido._flujo(_settings(tmp_path))

    assert pagina.tecleado.count(CLAVE) == 1
    assert pagina.tecleado.count(USUARIO) == 1
    assert asistido.estado()["fase"] == "caducado"
    # Queda anotado antes de teclear: el siguiente login automático no reintenta.
    assert reuters_autologin.clave_bloqueada(_settings(tmp_path))


def test_la_clave_una_sola_vez_aunque_el_disco_no_bloquee(tmp_path, entorno, monkeypatch):
    """El freno del propio flujo, sin ayuda del estado en disco."""
    monkeypatch.setattr(reuters_autologin, "clave_bloqueada", lambda settings: False)
    pagina = entorno.pagina_nueva(clave_vale=False)

    asistido._flujo(_settings(tmp_path))

    assert pagina.tecleado.count(CLAVE) == 1


def test_sin_poder_anotar_el_intento_no_teclea_la_clave(tmp_path, entorno, monkeypatch):
    monkeypatch.setattr(reuters_autologin, "_escribe_estado", lambda settings, estado: False)
    pagina = entorno.pagina_nueva(guion={5: _humano_entra})

    asistido._flujo(_settings(tmp_path))

    assert CLAVE not in pagina.tecleado


# --- 4. un solo flujo, lock y procesos ---------------------------------------------


def test_un_segundo_arranque_con_uno_en_marcha_no_lanza_otro(tmp_path, entorno, monkeypatch):
    suelta = threading.Event()
    lanzados: list[int] = []

    def flujo_largo(settings):
        lanzados.append(1)
        suelta.wait(5)

    monkeypatch.setattr(asistido, "_flujo", flujo_largo)
    settings = _settings(tmp_path)

    primero = asistido.arranca(settings)
    segundo = asistido.arranca(settings)
    suelta.set()

    assert primero["activo"] and segundo["activo"]
    assert segundo["fase"] == primero["fase"]
    assert len(lanzados) <= 1
    for hilo in threading.enumerate():
        if hilo.name == "reuters-asistido":
            hilo.join(2)
    assert len(lanzados) == 1


def test_el_lock_de_los_runs_se_toma_durante_el_flujo(tmp_path, entorno):
    entorno.pagina_nueva()

    asistido._flujo(_settings(tmp_path))

    assert entorno.lock_en_open == [True]


def test_con_una_busqueda_en_marcha_no_arranca_vnc(tmp_path, entorno, monkeypatch):
    monkeypatch.setattr(asistido, "ESPERA_LOCK_S", 0.01)
    entorno.pagina_nueva()
    with _RUN_LOCK:
        asistido._flujo(_settings(tmp_path))

    assert entorno.arranques_vnc == 0
    assert asistido.estado()["fase"] == "error"


def test_vnc_se_para_tambien_si_el_flujo_lanza(tmp_path, entorno):
    entorno.pagina_nueva()
    entorno.falla_open = RuntimeError("no arranca el navegador")

    asistido._flujo(_settings(tmp_path))

    assert entorno.arranques_vnc == 1
    assert entorno.paradas_vnc == 1
    assert asistido.estado()["fase"] == "error"
    assert "no arranca el navegador" in asistido.estado()["mensaje"]


def test_vnc_se_para_si_falla_a_mitad_de_la_sesion(tmp_path, entorno):
    pagina = entorno.pagina_nueva()
    pagina.falla_al_teclear_clave = True

    asistido._flujo(_settings(tmp_path))

    assert entorno.paradas_vnc == 1
    assert entorno.adaptador.cerrado
    assert asistido.estado()["fase"] == "error"


def test_el_estado_de_vnc_se_apaga_al_acabar(tmp_path, entorno):
    entorno.pagina_nueva()

    asistido._flujo(_settings(tmp_path))

    assert asistido.estado()["vnc_listo"] is False
    assert asistido.enlace_novnc(_settings(tmp_path), "servidor.ejemplo") is None


# --- 5. secretos --------------------------------------------------------------------


def test_ni_la_clave_de_reuters_ni_la_de_vnc_salen_en_logs_ni_estado(tmp_path, entorno, caplog):
    caplog.set_level(logging.DEBUG)
    pagina = entorno.pagina_nueva()
    pagina.falla_al_teclear_clave = True        # la excepción lleva la clave dentro

    asistido._flujo(_settings(tmp_path))

    clave_vnc = entorno.claves_vnc[0]
    publico = json.dumps(asistido.estado()) + caplog.text
    for secreto in (CLAVE, clave_vnc, USUARIO):
        assert secreto not in publico
    assert asistido.estado()["fase"] == "error"


def test_el_enlace_de_novnc_lleva_la_clave_solo_mientras_hay_vnc(tmp_path, monkeypatch):
    monkeypatch.setattr(asistido, "_ESTADO", asistido.Estado(fase="trabajando", vnc_listo=True))
    monkeypatch.setattr(asistido, "_CLAVE_VNC", "AbCd2345")
    settings = _settings(tmp_path)

    enlace = asistido.enlace_novnc(settings, "servidor.ejemplo")

    assert enlace == "http://servidor.ejemplo:6080/vnc.html?autoconnect=1&password=AbCd2345"
    assert "AbCd2345" not in json.dumps(asistido.estado())
    settings.novnc_url = "https://nas.ejemplo.org/novnc/vnc.html"
    assert asistido.enlace_novnc(settings, "servidor.ejemplo").startswith(
        "https://nas.ejemplo.org/novnc/vnc.html?autoconnect=1"
    )
    asistido._ESTADO.fase = "ok"
    assert asistido.enlace_novnc(settings, "servidor.ejemplo") is None


def test_la_clave_de_vnc_es_distinta_cada_vez_y_de_8_caracteres():
    claves = {asistido._clave_vnc() for _ in range(20)}
    assert len(claves) > 1
    assert all(len(c) == asistido.LARGO_CLAVE_VNC for c in claves)


# --- 6. los procesos de VNC de verdad (con Popen de pega) -----------------------------


class _Proceso:
    def __init__(self, muerto=False):
        self.muerto = muerto
        self.terminado = False
        self.returncode = 1 if muerto else None

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminado = True
        self.returncode = 0

    def wait(self, timeout=None):
        pass

    def kill(self):
        self.returncode = -9


def _popen_de_pega(monkeypatch, muertos=()):
    lanzados: list[tuple[list, _Proceso]] = []

    def popen(orden, **kw):
        proceso = _Proceso(muerto=orden[0] in muertos)
        lanzados.append((orden, proceso))
        return proceso

    monkeypatch.setattr(asistido.subprocess, "Popen", popen)
    monkeypatch.setattr(asistido, "ESPERA_ARRANQUE_VNC_S", 0)
    return lanzados


def test_x11vnc_va_solo_en_localhost_y_la_clave_no_va_en_la_linea_de_ordenes(monkeypatch):
    lanzados = _popen_de_pega(monkeypatch)

    vnc = asistido._arranca_vnc("AbCd2345")
    try:
        (orden_vnc, _), (orden_web, _) = lanzados
        assert orden_vnc[0] == "x11vnc" and "-localhost" in orden_vnc
        assert orden_vnc[orden_vnc.index("-display") + 1] == ":99"
        assert "AbCd2345" not in " ".join(orden_vnc + orden_web)
        assert vnc.ruta_clave.read_text().strip() == "AbCd2345"
        assert orden_web[0] == "websockify" and "6080" in orden_web
    finally:
        asistido._para_vnc(vnc)

    assert all(p.terminado for _, p in lanzados)
    assert not vnc.ruta_clave.exists()


def test_si_un_proceso_de_vnc_muere_al_nacer_se_paran_todos(monkeypatch):
    lanzados = _popen_de_pega(monkeypatch, muertos=("websockify",))

    with pytest.raises(RuntimeError, match="websockify se cerró al arrancar"):
        asistido._arranca_vnc("AbCd2345")

    assert lanzados[0][1].terminado        # x11vnc, que sí vivía, se paró


# --- 7. config, avisos y endpoints ------------------------------------------------------


def test_instrucciones_login_en_docker_da_el_enlace_del_panel(monkeypatch):
    from app.ingest import reuters_login as rl

    monkeypatch.setenv("NEWSPHOTOSTALKER_DOCKER", "1")
    monkeypatch.setattr(rl, "get_settings", lambda: SimpleNamespace(panel_url="http://servidor.ejemplo:8000/"))
    assert "http://servidor.ejemplo:8000/reuters/asistido" in rl.instrucciones_login()

    monkeypatch.setattr(rl, "get_settings", lambda: SimpleNamespace(panel_url=None))
    texto = rl.instrucciones_login()
    assert "/reuters/asistido" in texto and "http" not in texto


@pytest.mark.parametrize("valor,esperado", [(None, 15), (1, 1), (30, 30)])
def test_config_minutos_validos(valor, esperado):
    from app.config import _asistido_minutos

    assert _asistido_minutos(valor) == esperado


@pytest.mark.parametrize("valor", [0, -3, "15", 2.5, True])
def test_config_minutos_invalidos(valor):
    from app.config import _asistido_minutos

    with pytest.raises(ValueError, match="reuters_asistido_minutos"):
        _asistido_minutos(valor)


def test_config_urls_opcionales():
    from app.config import _url_opcional

    assert _url_opcional("panel_url", None) is None
    assert _url_opcional("panel_url", "http://servidor.ejemplo:8000") == "http://servidor.ejemplo:8000"
    with pytest.raises(ValueError, match="novnc_url"):
        _url_opcional("novnc_url", "servidor.ejemplo:6080")


def _ruta(main, path, metodo):
    for ruta in main.app.routes:
        if getattr(ruta, "path", None) == path and metodo in ruta.methods:
            return ruta
    raise AssertionError(f"no existe {metodo} {path}")


def _peticion(host="servidor.ejemplo"):
    return SimpleNamespace(url=SimpleNamespace(path="/reuters/asistido", hostname=host))


def _usuario():
    from app.models import User

    return User(id=1, username="yo", password_hash="x")


@pytest.fixture()
def panel(monkeypatch):
    from app import main

    monkeypatch.setattr(asistido, "_ESTADO", asistido.Estado())
    monkeypatch.setattr(asistido, "_CLAVE_VNC", None)
    return main


@pytest.mark.parametrize(
    "path,metodo",
    [("/reuters/asistido", "GET"), ("/reuters/asistido", "POST"), ("/reuters/asistido/estado", "GET")],
)
def test_los_endpoints_exigen_usuario_del_panel(panel, path, metodo):
    dependencias = [d.call for d in _ruta(panel, path, metodo).dependant.dependencies]
    assert panel.require_user in dependencias


def test_post_arranca_el_flujo_una_vez_y_get_estado_da_json(panel, monkeypatch):
    arranques: list[object] = []
    monkeypatch.setattr(asistido, "_flujo", lambda settings: arranques.append(settings))

    primero = json.loads(panel.reuters_asistido_start(user=_usuario()).body)
    for hilo in threading.enumerate():
        if hilo.name == "reuters-asistido":
            hilo.join(2)
    segundo = json.loads(panel.reuters_asistido_start(user=_usuario()).body)   # el falso no acabó

    assert primero["activo"] is True
    assert segundo["fase"] == primero["fase"]
    assert len(arranques) == 1
    estado = json.loads(panel.reuters_asistido_estado(user=_usuario()).body)
    assert set(estado) == {"fase", "mensaje", "activo", "vnc_listo", "reiniciable", "limite"}


def test_get_de_la_pagina_no_arranca_nada(panel, monkeypatch):
    arranques: list[object] = []
    monkeypatch.setattr(asistido, "_flujo", lambda settings: arranques.append(settings))

    respuesta = panel.reuters_asistido_page(request=_peticion(), user=_usuario())

    assert respuesta.status_code == 200
    assert "login asistido" in respuesta.body.decode()
    assert "Abrir noVNC" not in respuesta.body.decode()
    assert arranques == []
    assert asistido.estado()["fase"] == "inactivo"


def test_la_pagina_pinta_el_boton_de_novnc_con_la_clave_solo_si_hay_vnc(panel, monkeypatch):
    monkeypatch.setattr(asistido, "_ESTADO", asistido.Estado(fase="captcha", vnc_listo=True))
    monkeypatch.setattr(asistido, "_CLAVE_VNC", "AbCd2345")

    html = panel.reuters_asistido_page(request=_peticion(), user=_usuario()).body.decode()
    estado = panel.reuters_asistido_estado(user=_usuario()).body.decode()

    assert "password=AbCd2345" in html and "Abrir noVNC" in html
    assert "AbCd2345" not in estado


def test_un_ok_reciente_no_es_reiniciable_pero_un_caducado_si():
    reciente = asistido.Estado(fase="ok", actualizado=datetime.now(timezone.utc))
    viejo = asistido.Estado(
        fase="ok", actualizado=datetime.now(timezone.utc) - timedelta(seconds=asistido.OK_RECIENTE_S + 5)
    )
    assert reciente.como_dict()["reiniciable"] is False
    assert viejo.como_dict()["reiniciable"] is True
    assert asistido.Estado(fase="caducado").como_dict()["reiniciable"] is True
    assert asistido.Estado(fase="captcha").como_dict()["reiniciable"] is False


def test_el_panel_en_docker_enlaza_el_login_asistido(monkeypatch):
    from tests.test_reuters_login import _html_ajustes

    assert 'href="/reuters/asistido"' in _html_ajustes(monkeypatch, docker=True)
