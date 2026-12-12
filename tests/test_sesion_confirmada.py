"""Una caída de la sesión de Reuters se confirma antes de avisar.

El 24-10-2026 a las 07:00 UTC saltaron los dos correos de sesión caída y la
sesión estaba viva: en un minuto, 3 de 7 aperturas del navegador vieron el login
(o el servidor de auth) tras 3-4 s, y las demás iban bien. La web pasa un momento
por ``auth.thomsonreuters.com`` al renovar el token y la comprobación lo pillaba
a medio camino.

Tres capas, de dentro afuera: el adaptador espera y recarga antes de confirmar;
el keep-alive exige dos ticks seguidos caídos; y el lote no da por rota la
agencia por un ``SinSesionError`` que otra búsqueda del mismo lote desmiente.
Ninguna teclea credenciales ni pulsa nada en el login.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.ingest import keepalive
from app.ingest.live_base import LiveAdapterError, SinSesionError

URL_AUTH = "https://auth.thomsonreuters.com/authorize?state=x"
URL_AUTH_LIMPIA = "https://auth.thomsonreuters.com/authorize"
URL_ALL = "https://www.reutersconnect.com/all"
URL_LOGIN = "https://www.reutersconnect.com/login?url64=aHR0cHM6Ly8"
URL_LOGIN_LIMPIA = "https://www.reutersconnect.com/login"

PAGINA_SANA = '<html><body>Reuters Connect</body></html>'
LOGIN_CON_CAPTCHA = (
    "<html><body>Login | Reuters Connect"
    '<iframe src="https://geo.captcha-delivery.com/captcha/?y=2"></iframe>'
    "</body></html>"
)


# --- capa 1: el adaptador confirma en la propia página ----------------------


class _PaginaDeLogin:
    """Página que sirve el login/auth y, si toca, vuelve sola a Reuters.

    ``goto`` siempre acaba en la URL de login: es lo que hace Reuters al
    redirigir ``/all`` o la búsqueda cuando la sesión no está (o está
    renovándose). ``vuelve_tras`` cuenta cuántas esperas aguanta ahí antes de
    volver sola a ``/all``; ``None`` = no vuelve nunca.
    """

    def __init__(self, *, destino, vuelve_tras):
        self._destino = destino
        self._restantes = vuelve_tras
        self._url = destino
        self._html = LOGIN_CON_CAPTCHA if destino != URL_ALL else PAGINA_SANA
        self.gotos: list[str] = []

    @property
    def url(self):
        return self._url

    def goto(self, url, **kw):
        self.gotos.append(url)
        self._url = self._destino

    def wait_for_timeout(self, ms):
        if self._restantes is None:
            return
        if self._restantes > 0:
            self._restantes -= 1
        if self._restantes == 0:
            self._url = URL_ALL

    def wait_for_selector(self, *a, **k):
        raise TimeoutError("Page.wait_for_selector: Timeout 45000ms exceeded")

    def content(self):
        return self._html

    def title(self):
        return "Login | Reuters Connect"

    def query_selector_all(self, selector):
        return []

    def inner_text(self, selector, **kw):
        return ""


def _adaptador(tmp_path, pagina):
    """ReutersAdapter sin abrir navegador (mismo truco que el resto de pruebas)."""
    from app.ingest.reuters import ReutersAdapter

    ad = ReutersAdapter.__new__(ReutersAdapter)
    ad._page = pagina
    ad.url_caida = None
    ad.settings = SimpleNamespace(
        reuters_autologin=False,
        playwright=SimpleNamespace(timeout_ms=1000),
        data_dir=tmp_path,
    )
    return ad


def test_confirma_caida_ve_volver_la_redireccion(tmp_path):
    """Empieza en el servidor de auth y vuelve sola: NO es una caída.

    Y la URL que se anota pierde la query: la del servidor de auth lleva estado
    y no debe acabar en el aviso.
    """
    pagina = _PaginaDeLogin(destino=URL_AUTH, vuelve_tras=1)
    ad = _adaptador(tmp_path, pagina)

    assert ad.confirma_caida() is False
    assert ad.url_caida == URL_AUTH_LIMPIA
    assert pagina.gotos == []            # volvió durante la espera: ni recarga


def test_login_no_falla_si_la_pagina_vuelve_sola(tmp_path):
    """El caso real del 24-10-2026: un vistazo al login a mitad de renovación."""
    pagina = _PaginaDeLogin(destino=URL_AUTH, vuelve_tras=2)
    ad = _adaptador(tmp_path, pagina)

    assert ad.login() is None
    assert ad.url_caida == URL_AUTH_LIMPIA
    assert len(pagina.gotos) == 1        # solo el goto de login(): sin recarga


def test_confirma_caida_si_la_pagina_sigue_en_el_login(tmp_path):
    """Tras esperar y recargar sigue en el login: la caída es de verdad."""
    pagina = _PaginaDeLogin(destino=URL_LOGIN, vuelve_tras=None)
    ad = _adaptador(tmp_path, pagina)

    assert ad.confirma_caida() is True
    assert ad.url_caida == URL_LOGIN_LIMPIA


def test_login_sin_sesion_lleva_la_url_vista(tmp_path):
    """El error de login dice dónde se vio el login, sin query."""
    pagina = _PaginaDeLogin(destino=URL_LOGIN, vuelve_tras=None)
    ad = _adaptador(tmp_path, pagina)

    with pytest.raises(SinSesionError) as e:
        ad.login()

    assert "Vista en" in str(e.value)
    assert URL_LOGIN_LIMPIA in str(e.value)


def test_busqueda_con_caida_desmentida_es_reintentable(tmp_path):
    """``_sin_tarjetas`` con la caída desmentida: ni SinSesionError ni drama.

    Reuters pasó un momento por el login y volvió; el reintento del runner
    (15 s) puede encontrar tarjetas a la siguiente.
    """
    pagina = _PaginaDeLogin(destino=URL_LOGIN, vuelve_tras=1)
    ad = _adaptador(tmp_path, pagina)

    with pytest.raises(LiveAdapterError) as e:
        ad.search(kind="text", query="x", since=None, limit=10)

    assert not isinstance(e.value, SinSesionError)
    assert e.value.reintentable is True
    assert URL_LOGIN_LIMPIA in str(e.value)
    assert "volvió" in str(e.value)


# --- capa 2: el keep-alive exige dos ticks ----------------------------------


URL_CAIDA = "https://www.reutersconnect.com/login"


class _Contexto:
    """Contexto de Playwright de pega: sin cookies de acceso que anotar."""

    def cookies(self):
        return []


class _Pagina:
    def __init__(self):
        self.context = _Contexto()

    def goto(self, *a, **k):
        pass

    def wait_for_timeout(self, *a, **k):
        pass


class _Adaptador:
    """Adaptador de Reuters de pega: ni navegador, ni red."""

    def __init__(self, estado, *, confirma=True, estado_sin_confirmar=None):
        self.estado = estado
        self._confirma = confirma
        self._estado_sin_confirmar = estado_sin_confirmar or "viva"
        self.url_caida = None
        self.requires_login = True
        self.searched = None
        self._page = _Pagina()

    def open(self):
        pass

    @property
    def page(self):
        return self._page

    def bloqueo_ip(self):
        return False


    def estado_sesion(self):
        return self.estado

    def confirma_caida(self):
        if not self._confirma:
            self.estado = self._estado_sin_confirmar
            return False
        self.url_caida = URL_CAIDA
        return True

    def search(self, **kw):
        self.searched = kw
        return []

    def close(self):
        pass


def _engancha(monkeypatch, fake):
    """Sustituye el adaptador real y captura el canal de la sesión."""
    monkeypatch.setattr("app.ingest.reuters.ReutersAdapter", lambda s, c: fake)
    avisos: list[tuple] = []
    monkeypatch.setattr(
        keepalive.alerts, "vigila",
        lambda s, clave, ok, asunto, mensaje: avisos.append((clave, ok, mensaje)),
    )
    monkeypatch.setattr(keepalive.alerts, "record_run", lambda *a, **k: None)
    return avisos


def _un_tick(settings):
    keepalive._keepalive_locked(settings, SimpleNamespace())


def test_primer_tick_caido_no_avisa_y_deja_sospecha(tmp_path, monkeypatch):
    """Una caída confirmada en la página aún es solo una sospecha."""
    s = SimpleNamespace(reuters_autologin=False, data_dir=tmp_path)
    avisos = _engancha(monkeypatch, _Adaptador("caida"))

    _un_tick(s)

    assert avisos == []
    pendiente = keepalive.sospecha_pendiente(s)
    assert pendiente is not None
    assert pendiente["url"] == URL_CAIDA
    assert pendiente["desde"]


def test_segundo_tick_caido_avisa_una_vez_con_la_url(tmp_path, monkeypatch):
    """El aviso real sale al confirmarse en el tick siguiente, y lleva la URL."""
    s = SimpleNamespace(reuters_autologin=False, data_dir=tmp_path)
    avisos = _engancha(monkeypatch, _Adaptador("caida"))

    _un_tick(s)
    assert avisos == []
    _un_tick(s)

    assert len(avisos) == 1
    assert avisos[0][0] == "reuters-sesion"
    assert avisos[0][1] is False
    assert URL_CAIDA in avisos[0][2]


def test_un_tick_viva_descarta_la_sospecha(tmp_path, monkeypatch):
    """La primera prueba de vida borra la sospecha; el siguiente caído vuelve a
    ser solo sospecha (no hereda el aviso pendiente)."""
    s = SimpleNamespace(reuters_autologin=False, data_dir=tmp_path)
    keepalive.anota_sospecha(s, URL_CAIDA)

    avisos = _engancha(monkeypatch, _Adaptador("viva"))
    _un_tick(s)
    assert keepalive.sospecha_pendiente(s) is None
    assert [a[1] for a in avisos] == [True]

    avisos = _engancha(monkeypatch, _Adaptador("caida"))
    _un_tick(s)
    assert avisos == []
    assert keepalive.sospecha_pendiente(s) is not None


def test_caida_desmentida_en_la_pagina_no_deja_sospecha(tmp_path, monkeypatch):
    """Si el adaptador ve que la página volvió, el estado pasa a viva y no hay
    ni sospecha ni aviso."""
    s = SimpleNamespace(reuters_autologin=False, data_dir=tmp_path)
    avisos = _engancha(monkeypatch, _Adaptador("caida", confirma=False))

    _un_tick(s)

    assert keepalive.sospecha_pendiente(s) is None
    assert [a[1] for a in avisos] == [True]


def test_caida_desmentida_que_es_muro_va_a_la_rama_challenge(tmp_path, monkeypatch):
    """Al volver de la redirección la página puede ser el muro de DataDome:
    se reclasifica y va a su rama, en vez de tomarla por una sesión viva."""
    s = SimpleNamespace(reuters_autologin=False, data_dir=tmp_path)
    motivos: list[str] = []
    monkeypatch.setattr(
        keepalive, "marca_senal", lambda st, motivo="ok": motivos.append(motivo)
    )
    avisos = _engancha(
        monkeypatch, _Adaptador("caida", confirma=False, estado_sin_confirmar="challenge")
    )

    _un_tick(s)

    assert motivos == ["challenge de DataDome"]
    assert avisos == []
    assert keepalive.sospecha_pendiente(s) is None


def test_la_busqueda_que_ya_confirmo_no_se_confirma_otra_vez(tmp_path, monkeypatch):
    """``_sin_tarjetas`` ya confirmó la caída al mandar la búsqueda al login:
    repetir la confirmación sería otro viaje inútil."""
    s = SimpleNamespace(reuters_autologin=False, data_dir=tmp_path)
    fake = _Adaptador("viva")
    confirmaciones: list[bool] = []

    def _search(**kw):
        fake.estado = "caida"
        raise SinSesionError("Reuters mandó la búsqueda al login")

    def _confirma():
        confirmaciones.append(True)
        return True

    fake.search = _search
    fake.confirma_caida = _confirma
    avisos = _engancha(monkeypatch, fake)

    _un_tick(s)

    assert confirmaciones == []
    assert avisos == []
    assert keepalive.sospecha_pendiente(s) is not None


def test_anota_sospecha_dice_si_no_pudo_escribir(tmp_path):
    """Sin sitio en disco, el keep-alive tiene que enterarse para avisar ya."""
    fichero = tmp_path / "no_es_directorio"
    fichero.write_text("x")
    s = SimpleNamespace(reuters_autologin=False, data_dir=fichero)

    assert keepalive.anota_sospecha(s, URL_CAIDA) is False


def test_si_no_se_puede_anotar_la_sospecha_se_avisa_ya(tmp_path, monkeypatch):
    """Una caída real no puede quedarse callada porque no se pueda escribir la
    sospecha: se avisa en el primer tick."""
    fichero = tmp_path / "no_es_directorio"
    fichero.write_text("x")
    s = SimpleNamespace(reuters_autologin=False, data_dir=fichero)
    avisos = _engancha(monkeypatch, _Adaptador("caida"))

    _un_tick(s)

    assert len(avisos) == 1
    assert avisos[0][1] is False
    assert URL_CAIDA in avisos[0][2]


def test_una_sospecha_vieja_no_cuenta_ni_adelanta_el_aviso(tmp_path, monkeypatch):
    """Restos de hace días no pueden hacer saltar el aviso de hoy."""
    s = SimpleNamespace(reuters_autologin=False, data_dir=tmp_path, reuters_keepalive_minutes=60)
    vieja = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat(timespec="seconds")
    keepalive._ruta_sospecha(s).write_text(json.dumps({"desde": vieja, "url": URL_CAIDA}))
    assert keepalive.sospecha_pendiente(s) is None

    avisos = _engancha(monkeypatch, _Adaptador("caida"))
    _un_tick(s)

    assert avisos == []                  # el tick vuelve a ser el primero
    nueva = keepalive.sospecha_pendiente(s)
    assert nueva is not None and nueva["desde"] != vieja


def test_mientras_siga_caida_cada_tick_avisa(tmp_path, monkeypatch):
    """Si la caída dura, la sospecha no puede caducar y devolver el tick a la
    rama de «sospecha»: cada aviso la refresca con la fecha de ahora."""
    class _RelojFalso(datetime):
        momento = [datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)]

        @classmethod
        def now(cls, tz=None):
            return cls.momento[0]

    monkeypatch.setattr(keepalive, "datetime", _RelojFalso)
    s = SimpleNamespace(reuters_autologin=False, data_dir=tmp_path, reuters_keepalive_minutes=60)
    avisos = _engancha(monkeypatch, _Adaptador("caida"))

    _un_tick(s)                          # primer tick: sospecha
    assert avisos == []

    _RelojFalso.momento[0] += timedelta(minutes=90)
    _un_tick(s)                          # segundo tick: aviso (y refresca)
    assert len(avisos) == 1

    _RelojFalso.momento[0] += timedelta(minutes=90)
    _un_tick(s)                          # tercero: sigue en la rama de aviso
    assert len(avisos) == 2
    assert "La sospecha venía" in avisos[-1][2]


def test_sesion_ejercitada_descarta_la_sospecha(tmp_path, monkeypatch):
    """Una búsqueda real buena prueba que la sesión está viva."""
    s = SimpleNamespace(reuters_autologin=False, data_dir=tmp_path)
    _engancha(monkeypatch, _Adaptador("caida"))

    keepalive.anota_sospecha(s, URL_CAIDA)
    keepalive.sesion_ejercitada(s, "reuters", ok=True)
    assert keepalive.sospecha_pendiente(s) is None

    # Un run fallido no descarta nada.
    keepalive.anota_sospecha(s, URL_CAIDA)
    keepalive.sesion_ejercitada(s, "reuters", ok=False)
    assert keepalive.sospecha_pendiente(s) is not None


def test_fichero_de_sospecha_corrupto_cuenta_como_sin_sospecha(tmp_path):
    s = SimpleNamespace(reuters_autologin=False, data_dir=tmp_path)
    keepalive._ruta_sospecha(s).write_text("{no es json")

    assert keepalive.sospecha_pendiente(s) is None


# --- capa 3: el lote no da por rota la agencia ------------------------------


def _captura_lote(monkeypatch):
    from app.ingest import runner

    capturado: list[tuple] = []
    monkeypatch.setattr(
        runner.alerts, "record_run",
        lambda settings, agency, ok, error=None, **kw: capturado.append((agency, ok, error)),
    )
    monkeypatch.setattr(runner, "get_settings", lambda: None)
    return runner, capturado


def _resultado(sid, status, *, sin_sesion=False, message=""):
    from app.ingest.runner import RunResult

    return RunResult(sid, status, message=message, sin_sesion=sin_sesion)


def test_lote_descarta_las_sin_sesion_que_otra_busqueda_desmiente(monkeypatch):
    """La sesión es de toda la agencia: si una búsqueda sirvió, no está muerta."""
    runner, capturado = _captura_lote(monkeypatch)
    resultados = [
        ("reuters", _resultado(1, "error", sin_sesion=True, message="SinSesionError: login")),
        ("reuters", _resultado(2, "ok")),
        ("reuters", _resultado(3, "error", sin_sesion=True, message="SinSesionError: login")),
        ("reuters", _resultado(4, "ok")),
    ]

    runner._avisa_del_lote(resultados)

    assert capturado == [("reuters", True, None)]


def test_lote_entero_sin_sesion_sigue_siendo_fallo(monkeypatch):
    """Sin ningún éxito, todo igual que antes."""
    runner, capturado = _captura_lote(monkeypatch)
    resultados = [
        ("reuters", _resultado(1, "error", sin_sesion=True, message="SinSesionError: login")),
        ("reuters", _resultado(2, "error", sin_sesion=True, message="SinSesionError: otro")),
    ]

    runner._avisa_del_lote(resultados)

    assert len(capturado) == 1
    assert capturado[0][0] == "reuters"
    assert capturado[0][1] is False
    assert "SinSesionError" in capturado[0][2]


def test_lote_con_error_generico_y_un_exito_sigue_siendo_fallo(monkeypatch):
    """Solo se descartan las caídas de sesión, no cualquier fallo."""
    runner, capturado = _captura_lote(monkeypatch)
    resultados = [
        ("reuters", _resultado(1, "error", message="LiveAdapterError: sin tarjetas")),
        ("reuters", _resultado(2, "ok")),
    ]

    runner._avisa_del_lote(resultados)

    assert capturado == [("reuters", False, "LiveAdapterError: sin tarjetas")]
