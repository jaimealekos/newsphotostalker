"""Shared test setup: ensure the repo root is importable."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture(autouse=True)
def sin_espera_de_ritmo(monkeypatch):
    """El hueco entre peticiones HTTP se espera de verdad solo en producción.

    Sin esto, cada prueba que llame de verdad a ``get_html``/``_fetch_bytes``
    de Getty dormiría el hueco entero (2,5 s como mínimo). La prueba del propio
    ritmo vuelve a parchear esta costura y comprueba los segundos pedidos.
    """
    from app.ingest import http_base

    monkeypatch.setattr(http_base, "_espera_ritmo", lambda segundos: None)
