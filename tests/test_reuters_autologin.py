"""Login automático de Reuters: un intento por caída, y con todos sus frenos.

Sin red ni navegador: la página y el adaptador son de pega. Lo que se vigila es
lo que en agosto de 2026 costó el bloqueo de la cuenta por IP: ni un intento más
tras un fallo, ni con el captcha a la vista, ni sin dejar rastro antes de teclear.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.config import AgencyCredentials
from app.ingest import keepalive, reuters_autologin
from app.ingest.live_base import SinSesionError
from app.ingest.reuters_autologin import Resultado

USUARIO = "lector@ejemplo.org"
CLAVE = "S3cr3to-Muy-Raro"


# --- piezas de pega -----------------------------------------------------------


class _Pagina:
    """Página de Playwright de pega: anota cada acción y puede fallar a medida."""

    def __init__(self, *, clave_aparece=True, vuelve=True, falla_en=None, al_ir=None):
        self.acciones: list[tuple] = []
        self.captcha = False
        self.captcha_tras_usuario = False
        self.falla_content = False
        self._clave_aparece = clave_aparece
        self._vuelve = vuelve
        self._falla_en = falla_en
        self._al_ir = al_ir

    def _anota(self, nombre, *args):
        self.acciones.append((nombre, *args))
        if self._falla_en == nombre:
            raise RuntimeError(f"fallo simulado en {nombre} con {CLAVE}")

    def goto(self, url, **kw):
        if self._al_ir:
            self._al_ir()
        self._anota("goto", url)

    def wait_for_timeout(self, ms):
        pass

    def content(self):
        if self.falla_content:
            raise RuntimeError("la página se cerró")
        return "<iframe src='https://geo.captcha-delivery.com/captcha/'>" if self.captcha else "<html></html>"

    def query_selector(self, selector):
        return None

    def fill(self, selector, valor):
        self._anota("fill", selector, valor)

    def click(self, selector):
        self._anota("click", selector)
        if "signIn" in selector and self.captcha_tras_usuario:
            self.captcha = True

    def press(self, selector, tecla):
        self._anota("press", selector, tecla)

    def wait_for_selector(self, selector, **kw):
        self._anota("wait_for_selector", selector)
        if not self._clave_aparece:
            raise TimeoutError("Timeout 1000ms exceeded")

    def wait_for_url(self, destino, **kw):
        self._anota("wait_for_url")
        if not self._vuelve:
            raise TimeoutError("Timeout 60000ms exceeded")

    @property
    def tocada(self) -> bool:
        return bool(self.acciones)

    @property
    def rellenados(self) -> list[str]:
        return [a[2] for a in self.acciones if a[0] == "fill"]


class _Adaptador:
    def __init__(self, pagina, *, estado="viva"):
        self.page = pagina
        self._estado = estado

    def _datadome_challenge(self):
        return False  # como el real, que se traga los fallos: no debe usarse para decidir

    def bloqueo_ip(self):
        return False


    def estado_sesion(self):
        return self._estado


def _settings(tmp_path, *, activo=True, usuario=USUARIO, clave=CLAVE, pausa=24):
    return SimpleNamespace(
        data_dir=tmp_path,
        reuters_autologin=activo,
        reuters_autologin_pausa_horas=pausa,
        playwright=SimpleNamespace(timeout_ms=1000),
        credentials_for=lambda agencia: AgencyCredentials(username=usuario, password=clave),
    )


def _estado(tmp_path) -> dict:
    return json.loads((tmp_path / "reuters_autologin.json").read_text())


def _envejece_intento(tmp_path, horas=48):
    """Retrasa el último intento anotado, para que ya no cuente la pausa."""
    ruta = tmp_path / "reuters_autologin.json"
    dato = json.loads(ruta.read_text())
    dato["ultimo_intento"] = (
        datetime.now(timezone.utc) - timedelta(hours=horas)
    ).isoformat(timespec="seconds")
    ruta.write_text(json.dumps(dato))


# --- 1. desactivado o sin credenciales -----------------------------------------


def test_desactivado_no_toca_la_pagina(tmp_path):
    pagina = _Pagina()

    r = reuters_autologin.intenta_login(_settings(tmp_path, activo=False), _Adaptador(pagina))

    assert r.estado == "desactivado"
    assert not pagina.tocada
    assert not (tmp_path / "reuters_autologin.json").exists()


@pytest.mark.parametrize("usuario,clave", [(None, CLAVE), (USUARIO, None), ("", "")])
def test_sin_credenciales_no_toca_la_pagina(tmp_path, usuario, clave):
    pagina = _Pagina()

    r = reuters_autologin.intenta_login(
        _settings(tmp_path, usuario=usuario, clave=clave), _Adaptador(pagina)
    )

    assert r.estado == "sin_credenciales"
    assert not pagina.tocada


# --- 2. captcha ------------------------------------------------------------------


def test_captcha_en_el_login_no_rellena_nada(tmp_path):
    pagina = _Pagina()
    pagina.captcha = True

    r = reuters_autologin.intenta_login(_settings(tmp_path), _Adaptador(pagina))

    assert r.estado == "captcha"
    assert pagina.rellenados == []
    assert _estado(tmp_path)["resultado"] == "captcha"


def test_captcha_tras_enviar_el_usuario_no_teclea_la_clave(tmp_path):
    pagina = _Pagina()
    pagina.captcha_tras_usuario = True

    r = reuters_autologin.intenta_login(_settings(tmp_path), _Adaptador(pagina))

    assert r.estado == "captcha"
    assert pagina.rellenados == [USUARIO]


def test_sin_campo_de_clave_es_error_y_no_bloquea(tmp_path):
    pagina = _Pagina(clave_aparece=False)
    s = _settings(tmp_path)

    r = reuters_autologin.intenta_login(s, _Adaptador(pagina))

    assert r.estado == "error"
    assert pagina.rellenados == [USUARIO]
    assert reuters_autologin.puede_intentar(s).estado == "pausa"  # no "bloqueado"


# --- 3. éxito ----------------------------------------------------------------------


def test_exito_rellena_usuario_y_clave_en_orden_y_anota_el_login(tmp_path):
    pagina = _Pagina()

    r = reuters_autologin.intenta_login(_settings(tmp_path), _Adaptador(pagina))

    assert r.estado == "ok"
    assert pagina.rellenados == [USUARIO, CLAVE]
    assert pagina.acciones[0] == ("goto", reuters_autologin.LOGIN_URL)
    # La clave se envía con Enter en su campo, no con un submit global (los
    # botones del aviso de cookies también lo son).
    assert ("press", reuters_autologin.SEL_CLAVE, "Enter") in pagina.acciones
    assert ("click", reuters_autologin.SEL_ENVIAR) not in pagina.acciones
    assert pagina.acciones[-1][0] == "goto"  # recarga /all para comprobar la sesión
    assert _estado(tmp_path)["resultado"] == "ok"
    sesion = json.loads((tmp_path / "reuters_sesion.json").read_text())
    assert sesion["via"] == "login automático"


# --- 4. fallo: bloqueado hasta que un humano entre ---------------------------------


def test_fallo_bloquea_hasta_que_un_humano_entra(tmp_path):
    s = _settings(tmp_path)

    r = reuters_autologin.intenta_login(s, _Adaptador(_Pagina(), estado="caida"))
    assert r.estado == "fallo"

    _envejece_intento(tmp_path)  # pasada la pausa, sigue bloqueado
    pagina = _Pagina()
    r = reuters_autologin.intenta_login(s, _Adaptador(pagina))
    assert r.estado == "bloqueado"
    assert not pagina.tocada

    keepalive.marca_login_humano(s)  # un humano entra a mano
    assert reuters_autologin.puede_intentar(s) is None
    r = reuters_autologin.intenta_login(s, _Adaptador(_Pagina()))
    assert r.estado == "ok"


def test_clave_que_no_devuelve_a_reuters_es_fallo(tmp_path):
    r = reuters_autologin.intenta_login(_settings(tmp_path), _Adaptador(_Pagina(vuelve=False)))

    assert r.estado == "fallo"


# --- 5. pausa ------------------------------------------------------------------------


def test_pausa_entre_intentos_no_toca_la_pagina(tmp_path):
    s = _settings(tmp_path, pausa=24)
    reuters_autologin.intenta_login(s, _Adaptador(_Pagina(clave_aparece=False)))  # error
    pagina = _Pagina()

    r = reuters_autologin.intenta_login(s, _Adaptador(pagina))

    assert r.estado == "pausa"
    assert not pagina.tocada


def test_pasada_la_pausa_se_puede_volver_a_intentar(tmp_path):
    s = _settings(tmp_path, pausa=24)
    reuters_autologin.intenta_login(s, _Adaptador(_Pagina(clave_aparece=False)))
    _envejece_intento(tmp_path, horas=25)

    assert reuters_autologin.puede_intentar(s) is None


# --- 6. el intento se anota antes de teclear --------------------------------------


def test_el_intento_se_anota_antes_de_tocar_la_pagina(tmp_path):
    vistos: list[dict] = []
    pagina = _Pagina(al_ir=lambda: vistos.append(_estado(tmp_path)))

    reuters_autologin.intenta_login(_settings(tmp_path), _Adaptador(pagina))

    assert vistos[0]["resultado"] == "en_curso"
    assert vistos[0]["ultimo_intento"]


def test_excepcion_antes_de_la_clave_es_error(tmp_path):
    r = reuters_autologin.intenta_login(
        _settings(tmp_path), _Adaptador(_Pagina(falla_en="goto"))
    )

    assert r.estado == "error"


def test_excepcion_tras_la_clave_es_fallo_y_no_se_propaga(tmp_path):
    pagina = _Pagina(falla_en="wait_for_url")

    r = reuters_autologin.intenta_login(_settings(tmp_path), _Adaptador(pagina))

    assert r.estado == "fallo"
    assert _estado(tmp_path)["resultado"] == "fallo"


def test_si_no_se_puede_anotar_el_intento_no_se_intenta(tmp_path):
    # El temporal de escritura es un directorio: el estado no existe (se puede
    # intentar) pero no se puede anotar. Igual en Windows, Linux y macOS.
    (tmp_path / "reuters_autologin.json.tmp").mkdir()
    pagina = _Pagina()

    r = reuters_autologin.intenta_login(_settings(tmp_path), _Adaptador(pagina))

    assert r.estado == "error"
    assert not pagina.tocada


# --- 7. la contraseña no sale ---------------------------------------------------------


def test_la_clave_no_sale_en_logs_ni_en_el_detalle(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    pagina = _Pagina(falla_en="wait_for_url")  # su mensaje de error lleva la clave

    r = reuters_autologin.intenta_login(_settings(tmp_path), _Adaptador(pagina))

    assert CLAVE not in r.detalle
    assert CLAVE not in caplog.text
    assert USUARIO not in caplog.text
    assert CLAVE not in (tmp_path / "reuters_autologin.json").read_text()


# --- 8. enganche en el keep-alive -----------------------------------------------------


class _AdaptadorCaido:
    """Adaptador de pega del keep-alive: la sesión está caída y se confirma."""

    def __init__(self):
        self.url_caida = "https://www.reutersconnect.com/login"
        self.requires_login = True
        self.page = SimpleNamespace(
            goto=lambda *a, **k: None,
            wait_for_timeout=lambda *a, **k: None,
            context=SimpleNamespace(cookies=lambda: []),
        )

    def open(self):
        pass

    def estado_sesion(self):
        return "caida"

    def bloqueo_ip(self):
        return False


    def confirma_caida(self):
        return True

    def close(self):
        pass


def _keepalive(monkeypatch, tmp_path, resultado):
    """Dos ticks caídos con el login automático dando ``resultado``.

    Devuelve (avisos de vigila, avisos de informa, llamadas a intenta_login).
    """
    monkeypatch.setattr("app.ingest.reuters.ReutersAdapter", lambda s, c: _AdaptadorCaido())
    vigila: list[tuple] = []
    informa: list[tuple] = []
    llamadas: list[int] = []
    monkeypatch.setattr(
        keepalive.alerts, "vigila",
        lambda s, clave, ok, asunto, mensaje: vigila.append((clave, ok, asunto, mensaje)),
    )
    monkeypatch.setattr(keepalive.alerts, "record_run", lambda *a, **k: None)
    monkeypatch.setattr(
        keepalive.alerts, "informa", lambda s, asunto, mensaje: informa.append((asunto, mensaje))
    )
    monkeypatch.setattr(
        keepalive.reuters_autologin, "intenta_login",
        lambda s, adapter: llamadas.append(1) or resultado,
    )
    s = SimpleNamespace(data_dir=tmp_path)
    keepalive.marca_login_humano(s)
    for _ in range(2):  # el primer tick caído es solo sospecha
        keepalive._keepalive_locked(s, SimpleNamespace())
    return vigila, informa, llamadas


def test_keepalive_con_login_ok_no_manda_el_aviso_de_caducada(tmp_path, monkeypatch):
    vigila, informa, _ = _keepalive(monkeypatch, tmp_path, Resultado("ok", "sesión rehecha"))

    assert [v[:2] for v in vigila] == [("reuters-sesion", True)]
    assert len(informa) == 1
    assert informa[0][0] == "[newsphotostalker] sesión de Reuters rehecha sola"
    assert "La sesión aguantó" in informa[0][1]
    assert keepalive.sospecha_pendiente(SimpleNamespace(data_dir=tmp_path)) is None


def test_keepalive_con_login_ok_no_llama_falsa_a_la_caida(tmp_path, monkeypatch, caplog):
    """13-11-2026: tras rehacer la sesión, el log decía «falsa caída descartada…
    la sesión seguía viva». Estaba caída de verdad; la rehizo el login."""
    with caplog.at_level(logging.INFO, logger="keepalive"):
        _keepalive(monkeypatch, tmp_path, Resultado("ok", "sesión rehecha"))

    assert "falsa caída" not in caplog.text
    assert "seguía viva" not in caplog.text


def test_la_vida_de_la_sesion_se_mide_hasta_la_primera_caida(tmp_path, monkeypatch):
    """13-11-2026: el aviso dijo «aguantó 16,7 días» contando desde el login del
    27-10, pero la sesión cayó el 01-11 (4,1 días) y siguió caída por el bloqueo
    de IP. La medida acaba en la primera caída confirmada tras el login."""
    s = SimpleNamespace(data_dir=tmp_path)
    ahora = datetime.now(timezone.utc)
    keepalive._ruta_login_humano(s).write_text(json.dumps({
        "ultimo_login_humano": (ahora - timedelta(days=16.7)).isoformat(),
        "via": "login asistido",
        "caida_confirmada": (ahora - timedelta(days=12.6)).isoformat(),
    }))

    assert round(keepalive.dias_desde_login_humano(s), 1) == 4.1


def test_la_primera_caida_confirmada_queda_anotada_y_no_se_mueve(tmp_path, monkeypatch):
    s = SimpleNamespace(data_dir=tmp_path)
    ahora = datetime.now(timezone.utc)
    caida = (ahora - timedelta(days=12.6)).isoformat(timespec="seconds")
    keepalive._ruta_login_humano(s).write_text(json.dumps({
        "ultimo_login_humano": (ahora - timedelta(days=16.7)).isoformat(),
        "caida_confirmada": caida,
    }))

    keepalive.anota_caida(s)

    assert json.loads(keepalive._ruta_login_humano(s).read_text())["caida_confirmada"] == caida


def test_un_login_nuevo_borra_la_caida_anotada(tmp_path):
    s = SimpleNamespace(data_dir=tmp_path)
    keepalive.marca_login_humano(s)
    keepalive.anota_caida(s)
    assert "caida_confirmada" in json.loads(keepalive._ruta_login_humano(s).read_text())

    keepalive.marca_login_humano(s)

    assert "caida_confirmada" not in json.loads(keepalive._ruta_login_humano(s).read_text())


def test_keepalive_anota_la_caida_antes_del_login_automatico(tmp_path, monkeypatch):
    """Con captcha la sesión sigue caída: la fecha de la caída queda anotada
    para que los ticks de días después no alarguen la vida medida."""
    _keepalive(monkeypatch, tmp_path, Resultado("captcha", "captcha de DataDome en el login"))

    dato = json.loads(keepalive._ruta_login_humano(SimpleNamespace(data_dir=tmp_path)).read_text())
    assert dato.get("caida_confirmada")


def test_keepalive_con_captcha_avisa_de_caducada_con_la_linea_del_login(tmp_path, monkeypatch):
    vigila, informa, _ = _keepalive(
        monkeypatch, tmp_path, Resultado("captcha", "captcha de DataDome en el login")
    )

    assert informa == []
    assert len(vigila) == 1 and vigila[0][1] is False
    assert "ha caducado" in vigila[0][2]
    assert "Login automático: captcha — captcha de DataDome en el login." in vigila[0][3]
    assert "solo se intenta una vez por caída" in vigila[0][3]
    assert "no se automatiza a propósito" not in vigila[0][3]


def test_keepalive_con_login_desactivado_deja_el_aviso_como_antes(tmp_path, monkeypatch):
    vigila, informa, _ = _keepalive(monkeypatch, tmp_path, Resultado("desactivado", "off"))

    assert informa == []
    assert "Login automático" not in vigila[0][3]
    assert "El login no se automatiza a propósito" in vigila[0][3]


def test_keepalive_solo_intenta_el_login_en_la_caida_confirmada(tmp_path, monkeypatch):
    _, _, llamadas = _keepalive(monkeypatch, tmp_path, Resultado("desactivado", "off"))

    assert len(llamadas) == 1  # dos ticks caídos: solo el confirmado intenta


# --- 9. la búsqueda nunca intenta el login ---------------------------------------------


@pytest.mark.parametrize(
    "activo,frase",
    [
        (True, "El keep-alive intentará rehacerla una vez."),
        (False, "El login no se automatiza: Reuters bloquea la cuenta si se intenta."),
    ],
)
def test_la_busqueda_no_intenta_el_login_y_su_error_lo_dice(tmp_path, monkeypatch, activo, frase):
    from app.ingest.reuters import ReutersAdapter

    def _no_debe_llamarse(*a, **k):
        raise AssertionError("la búsqueda no debe intentar el login")

    monkeypatch.setattr(reuters_autologin, "intenta_login", _no_debe_llamarse)
    ad = ReutersAdapter.__new__(ReutersAdapter)
    ad._page = SimpleNamespace(goto=lambda *a, **k: None, wait_for_timeout=lambda ms: None)
    ad.url_caida = "https://www.reutersconnect.com/login"
    ad.settings = SimpleNamespace(data_dir=tmp_path, reuters_autologin=activo)
    ad._looks_logged_in = lambda: False
    ad.confirma_caida = lambda: True

    with pytest.raises(SinSesionError) as e:
        ad.login()

    assert str(e.value).endswith(frase)


# --- freno que resiste a un disco o un proceso roto --------------------------------------


def _bloqueado_sin_tocar(tmp_path, contenido):
    (tmp_path / "reuters_autologin.json").write_text(contenido)
    pagina = _Pagina()

    r = reuters_autologin.intenta_login(_settings(tmp_path), _Adaptador(pagina))

    assert r.estado == "bloqueado"
    assert not pagina.tocada


def test_estado_corrupto_bloquea(tmp_path):
    _bloqueado_sin_tocar(tmp_path, "{no es json")


def test_estado_que_no_es_un_objeto_bloquea(tmp_path):
    _bloqueado_sin_tocar(tmp_path, "[1, 2]")


def test_fecha_ilegible_bloquea(tmp_path):
    _bloqueado_sin_tocar(tmp_path, json.dumps({"ultimo_intento": "ayer", "resultado": "error"}))


def test_sin_fichero_de_estado_se_puede_intentar(tmp_path):
    assert reuters_autologin.puede_intentar(_settings(tmp_path)) is None


def test_la_escritura_del_estado_es_atomica(tmp_path, monkeypatch):
    """Si el reemplazo falla, el fichero anterior queda intacto."""
    s = _settings(tmp_path)
    reuters_autologin._escribe_estado(s, {"ultimo_intento": "x", "resultado": "error", "detalle": ""})
    antes = (tmp_path / "reuters_autologin.json").read_text()

    def _falla(*a, **k):
        raise OSError("disco lleno")

    monkeypatch.setattr(reuters_autologin.os, "replace", _falla)

    assert reuters_autologin._escribe_estado(s, {"resultado": "ok"}) is False
    assert (tmp_path / "reuters_autologin.json").read_text() == antes


def test_la_clave_se_anota_como_enviada_antes_de_teclearla(tmp_path):
    vistos: list[str] = []
    pagina = _Pagina()
    original = pagina.fill

    def _fill(selector, valor):
        vistos.append(_estado(tmp_path)["resultado"])
        original(selector, valor)

    pagina.fill = _fill

    reuters_autologin.intenta_login(_settings(tmp_path), _Adaptador(pagina))

    assert vistos == ["en_curso", "clave_enviada"]


@pytest.mark.parametrize("resultado", ["en_curso", "clave_enviada"])
def test_proceso_muerto_a_medias_bloquea_hasta_login_humano(tmp_path, resultado):
    s = _settings(tmp_path)
    (tmp_path / "reuters_autologin.json").write_text(json.dumps({
        "ultimo_intento": (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat(timespec="seconds"),
        "resultado": resultado, "detalle": "",
    }))
    assert reuters_autologin.puede_intentar(s).estado == "bloqueado"

    keepalive.marca_login_humano(s)

    assert reuters_autologin.puede_intentar(s) is None


def test_si_no_se_puede_guardar_el_resultado_el_disco_sigue_bloqueando(tmp_path, monkeypatch, caplog):
    s = _settings(tmp_path)
    escribir = reuters_autologin._escribe_estado
    monkeypatch.setattr(
        reuters_autologin, "_escribe_estado",
        lambda st, estado: escribir(st, estado) if estado["resultado"] in ("en_curso", "clave_enviada") else False,
    )
    caplog.set_level(logging.WARNING)

    r = reuters_autologin.intenta_login(s, _Adaptador(_Pagina()))

    assert r.estado == "ok"
    assert _estado(tmp_path)["resultado"] == "clave_enviada"
    assert "no se pudo guardar el resultado" in caplog.text
    _envejece_intento(tmp_path)  # el login que dejó el propio intento es posterior: no bloquea
    assert reuters_autologin.puede_intentar(s) is None


def test_si_no_se_puede_guardar_el_resultado_de_un_error_bloquea(tmp_path, monkeypatch):
    s = _settings(tmp_path)
    escribir = reuters_autologin._escribe_estado
    monkeypatch.setattr(
        reuters_autologin, "_escribe_estado",
        lambda st, estado: escribir(st, estado) if estado["resultado"] == "en_curso" else False,
    )

    r = reuters_autologin.intenta_login(s, _Adaptador(_Pagina(clave_aparece=False)))

    assert r.estado == "error"
    monkeypatch.undo()
    _envejece_intento(tmp_path)
    assert reuters_autologin.puede_intentar(s).estado == "bloqueado"


# --- captcha que no se puede comprobar ---------------------------------------------------


def test_si_falla_la_comprobacion_del_captcha_no_se_teclea(tmp_path):
    """Con el adaptador REAL, cuyo ``_datadome_challenge`` devuelve False si
    ``content()`` lanza: aun así no se teclea nada."""
    from app.ingest.reuters import ReutersAdapter

    pagina = _Pagina()
    pagina.falla_content = True
    adaptador = ReutersAdapter.__new__(ReutersAdapter)
    adaptador._page = pagina

    r = reuters_autologin.intenta_login(_settings(tmp_path), adaptador)

    assert r.estado == "captcha"
    assert pagina.rellenados == []


def test_el_estado_admite_caracteres_fuera_de_cp1252(tmp_path):
    s = _settings(tmp_path)
    detalle = "fallo Ж 中"  # cirílico y chino: no caben en cp1252

    assert reuters_autologin._escribe_estado(
        s, {"ultimo_intento": "x", "resultado": "error", "detalle": detalle}
    ) is True
    assert reuters_autologin._lee_estado(s)["detalle"] == detalle


def test_escribir_el_estado_captura_valueerror(tmp_path, monkeypatch):
    def _falla(*a, **k):
        raise ValueError("sin codificar")

    monkeypatch.setattr(reuters_autologin.os, "replace", _falla)

    assert reuters_autologin._escribe_estado(_settings(tmp_path), {"resultado": "x"}) is False


def test_el_detalle_sin_campo_de_clave_dice_la_causa(tmp_path):
    r = reuters_autologin.intenta_login(_settings(tmp_path), _Adaptador(_Pagina(clave_aparece=False)))

    assert "TimeoutError" in r.detalle


# --- aviso suelto y configuración ------------------------------------------------------


def test_informa_envia_un_aviso_suelto_solo_si_los_avisos_estan_activos(monkeypatch):
    from app import alerts

    enviados: list[tuple] = []
    monkeypatch.setattr(alerts, "_post", lambda cfg, asunto, mensaje: enviados.append((asunto, mensaje)) or True)

    def _con(enabled, url):
        return SimpleNamespace(alerts=SimpleNamespace(enabled=enabled, webhook_url=url))

    alerts.informa(_con(False, "http://x"), "a", "m")
    alerts.informa(_con(True, None), "a", "m")
    assert enviados == []

    alerts.informa(_con(True, "http://x"), "asunto", "mensaje")
    alerts.informa(_con(True, "http://x"), "asunto", "mensaje")
    assert enviados == [("asunto", "mensaje")] * 2  # sin flancos: cada llamada envía


def test_la_configuracion_por_defecto_deja_el_login_apagado():
    from app.config import Settings

    s = Settings()
    assert s.reuters_autologin is False
    assert s.reuters_autologin_pausa_horas == 24


@pytest.mark.parametrize("valor", ["false", "true", 1, 0, "si", []])
def test_config_autologin_solo_acepta_booleanos_reales(valor):
    from app.config import _autologin_flag

    with pytest.raises(ValueError, match="reuters_autologin debe ser true o false"):
        _autologin_flag(valor)


def test_config_autologin_acepta_booleanos_y_vacio():
    from app.config import _autologin_flag

    assert _autologin_flag(True) is True
    assert _autologin_flag(False) is False
    assert _autologin_flag(None) is False


@pytest.mark.parametrize("valor", [0, -3, "24", 1.5, True])
def test_config_pausa_horas_exige_entero_positivo(valor):
    from app.config import _autologin_pausa_horas

    with pytest.raises(ValueError, match="reuters_autologin_pausa_horas"):
        _autologin_pausa_horas(valor)


def test_config_pausa_horas_por_defecto_y_valida():
    from app.config import _autologin_pausa_horas

    assert _autologin_pausa_horas(None) == 24
    assert _autologin_pausa_horas(1) == 1
