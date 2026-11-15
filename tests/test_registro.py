"""El log va a un fichero rotativo en data/, también bajo Docker.

15-11-2026: un redespliegue recreó el contenedor y se llevó todo
`docker compose logs`, con la historia del bloqueo de Reuters de octubre. En
Docker no se pasa por run.py, así que nada escribía a fichero.
"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler

import pytest

from app import registro


@pytest.fixture
def raiz():
    """El registro raíz, vacío durante la prueba y como estaba al acabar."""
    raiz = logging.getLogger()
    previos, nivel = raiz.handlers[:], raiz.level
    raiz.handlers.clear()
    yield raiz
    for manejador in raiz.handlers:
        manejador.close()
    raiz.handlers[:] = previos
    raiz.setLevel(nivel)


def _vacia(raiz):
    for manejador in raiz.handlers:
        manejador.flush()


def test_escribe_en_data_con_fecha_completa(tmp_path, raiz):
    registro.monta_registro(tmp_path)
    logging.getLogger("keepalive").info("sesión Reuters viva")
    _vacia(raiz)

    linea = (tmp_path / registro.NOMBRE).read_text(encoding="utf-8").strip()
    assert "keepalive: sesión Reuters viva" in linea
    # Con fecha: semanas después hay que saber de qué día es cada línea.
    assert linea[:10].count("-") == 2 and linea[:4].isdigit()


def test_el_fichero_rota_y_no_crece_sin_limite(tmp_path, raiz):
    registro.monta_registro(tmp_path)

    ficheros = [h for h in raiz.handlers if isinstance(h, RotatingFileHandler)]
    assert len(ficheros) == 1
    assert ficheros[0].maxBytes == registro.MAX_BYTES > 0
    assert ficheros[0].backupCount == registro.COPIAS > 0


def test_montarlo_dos_veces_no_duplica_lineas(tmp_path, raiz):
    """run.py lo monta y luego importa app.main, que lo vuelve a pedir."""
    registro.monta_registro(tmp_path)
    registro.monta_registro(tmp_path)
    logging.getLogger("prueba").warning("una vez")
    _vacia(raiz)

    assert (tmp_path / registro.NOMBRE).read_text(encoding="utf-8").count("una vez") == 1


def test_sin_consola_sigue_escribiendo_a_fichero(tmp_path, raiz, monkeypatch):
    monkeypatch.setattr(registro.sys, "stdout", None)  # como bajo pythonw.exe
    registro.monta_registro(tmp_path)
    logging.getLogger("prueba").warning("algo que contar")
    _vacia(raiz)

    assert "algo que contar" in (tmp_path / registro.NOMBRE).read_text(encoding="utf-8")


def test_sin_sitio_donde_escribir_avisa_y_deja_la_consola(tmp_path, raiz, caplog):
    ocupado = tmp_path / "es_un_fichero"
    ocupado.write_text("")

    registro.monta_registro(ocupado)  # data_dir que no puede ser carpeta

    assert not any(isinstance(h, RotatingFileHandler) for h in raiz.handlers)
    assert "no se puede escribir el log" in caplog.text
