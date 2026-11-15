"""Registro de la aplicación: por pantalla y a un fichero rotativo en ``data/``.

Vive en la app y no solo en run.py: Docker arranca ``uvicorn app.main:app`` sin
pasar por run.py, y su log solo quedaba en ``docker compose logs``, que se borra
al recrear el contenedor. Un redespliegue del 15-11-2026 se llevó así la historia
del bloqueo de Reuters de octubre. ``data/`` es el volumen que sobrevive.
"""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

NOMBRE = "newsphotostalker.log"
# Tamaño de cada fichero antes de rotar y ficheros viejos que se guardan: unos
# 60 MB en total, semanas de historia al ritmo de ZOETROPE (keep-alive horario
# y un lote al día).
MAX_BYTES = 10 * 1024 * 1024
COPIAS = 5
FORMATO = "%(asctime)s  %(levelname)-7s %(name)s: %(message)s"
FECHA = "%Y-%m-%d %H:%M:%S"

log = logging.getLogger("registro")


def monta_registro(data_dir: Path) -> None:
    """Monta consola y fichero en el registro raíz. Llamarlo dos veces no
    duplica nada: run.py lo monta y luego app.main lo vuelve a pedir."""
    raiz = logging.getLogger()
    raiz.setLevel(logging.INFO)
    formato = logging.Formatter(FORMATO, datefmt=FECHA)

    # Con pythonw.exe no hay salida estándar: entonces solo queda el fichero.
    hay_consola = any(type(h) is logging.StreamHandler for h in raiz.handlers)
    if sys.stdout is not None and not hay_consola:
        consola = logging.StreamHandler()
        consola.setFormatter(formato)
        raiz.addHandler(consola)

    destino = (Path(data_dir) / NOMBRE).resolve()
    if any(
        isinstance(h, RotatingFileHandler) and Path(h.baseFilename) == destino
        for h in raiz.handlers
    ):
        return
    try:
        destino.parent.mkdir(parents=True, exist_ok=True)
        fichero = RotatingFileHandler(
            destino, maxBytes=MAX_BYTES, backupCount=COPIAS, encoding="utf-8"
        )
    except OSError as exc:
        log.warning(
            "no se puede escribir el log en %s (%s): solo queda la consola; "
            "revisa que data_dir exista y se pueda escribir",
            destino, exc,
        )
        return
    fichero.setFormatter(formato)
    raiz.addHandler(fichero)
