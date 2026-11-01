"""Descarga por un módulo Python propio (``agencies.<agencia>.fetcher``).

Si la configuración de una agencia por HTTP (Getty/AFP) apunta a un fichero
``.py``, sus páginas y fotos se piden con la función ``fetch`` de ese fichero en
vez de con curl. El módulo lo escribe y mantiene quien lo configura; el programa
solo lo carga y le pasa las URL.

Contrato del módulo::

    def fetch(url: str, timeout: int) -> tuple[int, bytes]:
        '''Devuelve (código HTTP, cuerpo).'''
"""

from __future__ import annotations

import importlib.util
from functools import lru_cache
from pathlib import Path
from typing import Callable

from .fetcher import FetchError

#: segundos que se conceden a cada petición, los mismos que al curl de serie
TIMEOUT_S = 40

Fetch = Callable[[str, int], tuple[int, bytes]]


@lru_cache(maxsize=None)
def carga(ruta: str) -> Fetch:
    """Importa el fichero ``ruta`` y devuelve su ``fetch``; error claro si no vale."""
    path = Path(ruta)
    if not path.is_file():
        raise FetchError(ruta, None, f"no existe el módulo de descarga {ruta}: crea el fichero o quita el ajuste fetcher")
    spec = importlib.util.spec_from_file_location(f"fetcher_propio_{path.stem}", path)
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    fn = getattr(modulo, "fetch", None)
    if not callable(fn):
        raise FetchError(ruta, None, f"{ruta} no define fetch(url, timeout) -> (código, cuerpo)")
    return fn


def baja(ruta: str, url: str) -> bytes:
    """Pide ``url`` con el módulo de ``ruta``; un código >= 400 es FetchError."""
    try:
        status, body = carga(ruta)(url, TIMEOUT_S)
    except FetchError:
        raise
    except Exception as exc:
        raise FetchError(url, None, f"el módulo {ruta} falló: {type(exc).__name__}: {exc}") from exc
    if status >= 400:
        raise FetchError(url, status, f"(módulo {Path(ruta).name})")
    return body
