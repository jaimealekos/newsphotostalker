"""Rastro de las cookies de acceso de Reuters para diagnosticar la caducidad.

El keep-alive mantiene viva la sesión, pero cuando muere no quedaba ninguna
prueba de CUÁNDO dejaron de renovarse las cookies de ``auth.thomsonreuters.com``.
Este módulo apunta en cada pasada qué cookies de acceso hay y cuándo caducan
—jamás su valor— para que el aviso pueda decir con datos cuál fue la última
renovación vista.

Es un extra: ningún fallo (contexto ajeno, disco) puede tumbar el keep-alive.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from types import SimpleNamespace

from app.ingest import cookies_auth

#: Caducidades de ejemplo (epoch UTC). Fijas para que las pruebas no dependan
#: del reloj: 2026-10-02T00:00Z y 2026-10-10T04:00Z.
CAD_1 = 1790899200  # 2026-10-02T00:00:00+00:00
CAD_2 = 1791604800  # 2026-10-10T04:00:00+00:00


class _Contexto:
    """Contexto de Playwright de pega: solo sabe devolver cookies."""

    def __init__(self, cookies):
        self._cookies = cookies

    def cookies(self):
        return self._cookies


class _ContextoRoto:
    def cookies(self):
        raise RuntimeError("el navegador se cerró antes de leer las cookies")


def _entradas(settings) -> list[dict]:
    ruta = cookies_auth._ruta(settings)
    return [json.loads(l) for l in ruta.read_text(encoding="utf-8").splitlines()]


def _escribe_historial(settings, entradas: list[dict]) -> None:
    ruta = cookies_auth._ruta(settings)
    ruta.parent.mkdir(parents=True, exist_ok=True)
    ruta.write_text(
        "\n".join(json.dumps(e) for e in entradas) + "\n", encoding="utf-8"
    )


def test_anota_solo_las_cookies_de_thomsonreuters_y_sin_valores(tmp_path):
    """Solo cuenta el dominio de acceso, y NUNCA guarda el valor de la cookie."""
    s = SimpleNamespace(data_dir=tmp_path)
    contexto = _Contexto(
        [
            {"name": "auth0", "value": "SECRETO", "domain": ".auth.thomsonreuters.com",
             "expires": CAD_1},
            {"name": "datadome", "value": "OTRO", "domain": ".reuters.com",
             "expires": CAD_1},
            {"name": "mexlogin", "value": "X", "domain": "auth.thomsonreuters.com",
             "expires": -1},  # cookie de sesión: sin caducidad
        ]
    )

    cookies_auth.anota(s, contexto, "viva")

    entradas = _entradas(s)
    assert len(entradas) == 1
    assert entradas[0]["estado"] == "viva"
    assert set(entradas[0]["cookies"]) == {"auth0", "mexlogin"}
    # De sesión -> null; con caducidad -> ISO UTC en segundos.
    assert entradas[0]["cookies"]["mexlogin"] is None
    assert entradas[0]["cookies"]["auth0"].startswith("2026-10-02T00:00:00")
    # Ni el nombre del campo ni el valor de ninguna cookie quedan escritos.
    volcado = json.dumps(entradas)
    assert "value" not in volcado
    assert "SECRETO" not in volcado and "OTRO" not in volcado


def test_conserva_solo_las_ultimas_entradas(tmp_path):
    """A una anotación por hora, 500 son ~3 semanas: se recorta por el principio."""
    s = SimpleNamespace(data_dir=tmp_path)
    for i in range(cookies_auth.MAX_ENTRADAS + 1):
        ctx = _Contexto(
            [{"name": "auth0", "value": "v", "domain": ".auth.thomsonreuters.com",
              "expires": CAD_1 + i}]
        )
        cookies_auth.anota(s, ctx, "viva")

    entradas = _entradas(s)
    assert len(entradas) == cookies_auth.MAX_ENTRADAS
    # Las conservadas son las MÁS NUEVAS: la primera (i=0) se fue, la i=1 queda
    # la primera y la i=500 la última.
    primera = datetime.fromtimestamp(CAD_1 + 1, timezone.utc).isoformat(timespec="seconds")
    ultima = datetime.fromtimestamp(
        CAD_1 + cookies_auth.MAX_ENTRADAS, timezone.utc
    ).isoformat(timespec="seconds")
    assert entradas[0]["cookies"]["auth0"] == primera
    assert entradas[-1]["cookies"]["auth0"] == ultima


def test_resumen_senala_la_ultima_renovacion(tmp_path):
    """Historial con una renovación y luego caducidades fijas: resumen la nombra."""
    s = SimpleNamespace(data_dir=tmp_path)
    _escribe_historial(
        s,
        [
            {"ts": "2026-10-01T00:00:00+00:00", "estado": "viva",
             "cookies": {"auth0": "2026-10-02T00:00:00+00:00"}},
            {"ts": "2026-10-09T04:00:00+00:00", "estado": "viva",
             "cookies": {"auth0": "2026-10-10T04:00:00+00:00"}},  # renueva aquí
            {"ts": "2026-10-09T10:00:00+00:00", "estado": "viva",
             "cookies": {"auth0": "2026-10-10T04:00:00+00:00"}},
            {"ts": "2026-10-10T04:00:00+00:00", "estado": "viva",
             "cookies": {"auth0": "2026-10-10T04:00:00+00:00"}},
        ],
    )

    assert cookies_auth.resumen(s) == (
        "Última renovación vista de las cookies de acceso: 2026-10-09T04:00Z "
        "(caducaban 2026-10-10T04:00Z). "
        "Última comprobación con cookies de acceso: 2026-10-10T04:00Z."
    )


def test_resumen_sin_fichero_es_vacio(tmp_path):
    assert cookies_auth.resumen(SimpleNamespace(data_dir=tmp_path)) == ""


def test_resumen_sin_renovaciones_lo_dice(tmp_path):
    """Si nunca cambió una caducidad, lo dice y da desde cuándo hay registro."""
    s = SimpleNamespace(data_dir=tmp_path)
    _escribe_historial(
        s,
        [
            {"ts": "2026-10-01T00:00:00+00:00", "estado": "viva",
             "cookies": {"auth0": "2026-10-10T04:00:00+00:00"}},
            {"ts": "2026-10-02T00:00:00+00:00", "estado": "viva",
             "cookies": {"auth0": "2026-10-10T04:00:00+00:00"}},
        ],
    )

    r = cookies_auth.resumen(s)
    assert "No se ha visto ninguna renovación" in r
    assert "2026-10-01T00:00Z" in r  # desde cuándo hay registro
    assert "2026-10-02T00:00Z" in r  # última comprobación


def test_resumen_si_la_ultima_no_tiene_cookies_lo_dice(tmp_path):
    """En la última pasada no había cookies de acceso: también queda dicho."""
    s = SimpleNamespace(data_dir=tmp_path)
    _escribe_historial(
        s,
        [
            {"ts": "2026-10-01T00:00:00+00:00", "estado": "viva",
             "cookies": {"auth0": "2026-10-02T00:00:00+00:00"}},
            {"ts": "2026-10-09T04:00:00+00:00", "estado": "viva",
             "cookies": {"auth0": "2026-10-10T04:00:00+00:00"}},  # renueva aquí
            {"ts": "2026-10-10T04:00:00+00:00", "estado": "caida", "cookies": {}},
        ],
    )

    r = cookies_auth.resumen(s)
    assert "Última renovación vista" in r
    assert "no había cookies de acceso" in r


def test_anota_no_propaga_si_el_contexto_revienta(tmp_path, caplog):
    """Un contexto que lanza (o sin ``cookies``) se registra y no rompe nada."""
    s = SimpleNamespace(data_dir=tmp_path)
    with caplog.at_level(logging.WARNING, logger="cookies_auth"):
        cookies_auth.anota(s, _ContextoRoto(), "viva")  # no debe lanzar
        cookies_auth.anota(s, SimpleNamespace(), "viva")  # contexto sin cookies()
    # No se anotó nada, pero tampoco voló, y quedó el aviso.
    assert not cookies_auth._ruta(s).exists()
    assert any("cookies de acceso de Reuters" in r.message for r in caplog.records)


def test_anota_no_propaga_si_el_disco_falla(tmp_path, caplog):
    """Un data_dir imposible se registra como aviso, nunca como excepción."""
    s = SimpleNamespace(data_dir=tmp_path / "no" / "existe" / "y" / "es" / "fichero")
    (tmp_path / "no").write_text("soy un fichero, no un directorio")
    with caplog.at_level(logging.WARNING, logger="cookies_auth"):
        cookies_auth.anota(s, _Contexto([]), "viva")  # no debe lanzar
    assert any("revisa permisos y espacio de data_dir" in r.message for r in caplog.records)


def test_una_linea_corrupta_no_rompe_el_resumen(tmp_path, caplog):
    """JSON no-objeto o a medias se descarta y se registra con su número de línea."""
    s = SimpleNamespace(data_dir=tmp_path)
    ruta = cookies_auth._ruta(s)
    ruta.parent.mkdir(parents=True, exist_ok=True)
    ruta.write_text(
        "5\n"  # JSON válido pero no un objeto: daría AttributeError en resumen
        + '{"ts": "2026-10-01T00:00:00+00:00", "estado": "viva", "cookies": "no"}\n'
        + json.dumps(
            {"ts": "2026-10-02T00:00:00+00:00", "estado": "viva",
             "cookies": {"auth0": "2026-10-10T04:00:00+00:00"}}
        )
        + "\n",
        encoding="utf-8",
    )
    with caplog.at_level(logging.WARNING, logger="cookies_auth"):
        r = cookies_auth.resumen(s)
    assert "No se ha visto ninguna renovación" in r
    # El aviso nombra las líneas descartadas (1 y 2).
    assert any("línea 1" in rec.message for rec in caplog.records)
    assert any("línea 2" in rec.message for rec in caplog.records)
