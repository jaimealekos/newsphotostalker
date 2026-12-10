"""Calendario de resultados por búsqueda.

El cálculo se prueba contra SQLite en memoria y la ruta se llama directamente,
sin levantar el servidor web.
"""

from __future__ import annotations

import itertools
import json
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import main, services
from app.database import Base
from app.models import Asset, Search, User

_ids = itertools.count(1)


@pytest.fixture()
def session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


@pytest.fixture()
def user(session):
    u = User(username="yo", password_hash="x")
    session.add(u)
    session.flush()
    return u


def _search(session, user, name="b", **kw):
    defaults = dict(name=name, agency="ap", kind="text", query=name, user_id=user.id)
    defaults.update(kw)
    search = Search(**defaults)
    session.add(search)
    session.flush()
    return search


def _add(session, search, *, captured_at=None, downloaded_at=None):
    asset = Asset(
        search_id=search.id,
        agency=search.agency,
        external_id=f"foto-{next(_ids)}",
        captured_at=captured_at,
        downloaded_at=downloaded_at or datetime(2026, 12, 5, 12, tzinfo=timezone.utc),
        file_bytes=1,
    )
    session.add(asset)
    session.flush()
    return asset


def _utc(year, month, day, hour=12):
    return datetime(year, month, day, hour, tzinfo=timezone.utc)


# --- cálculo ---------------------------------------------------------------
def test_cuenta_por_dia_y_no_mezcla(session, user):
    search = _search(session, user)
    otra = _search(session, user, name="otra")
    _add(session, search, captured_at=_utc(2026, 12, 5, 9))
    _add(session, search, captured_at=_utc(2026, 12, 5, 21))
    _add(session, search, captured_at=_utc(2026, 11, 5))
    _add(session, otra, captured_at=_utc(2026, 12, 5))

    assert services.calendar_days(session, search, 2026, 12) == {5: 2}


def test_sin_fecha_de_toma_cuenta_por_la_descarga(session, user):
    search = _search(session, user)
    _add(session, search, captured_at=None, downloaded_at=_utc(2026, 12, 7, 23))

    assert services.calendar_days(session, search, 2026, 12) == {7: 1}


def test_el_primer_dia_del_mes_siguiente_no_entra(session, user):
    search = _search(session, user)
    _add(session, search, captured_at=_utc(2026, 12, 31, 23))
    _add(session, search, captured_at=_utc(2027, 1, 1, 0))

    assert services.calendar_days(session, search, 2026, 12) == {31: 1}


# --- ruta ------------------------------------------------------------------
def test_la_ruta_devuelve_los_dias_y_el_mes_pedido(session, user):
    search = _search(session, user)
    _add(session, search, captured_at=_utc(2026, 3, 2, 8))
    _add(session, search, captured_at=_utc(2026, 3, 2, 18))
    _add(session, search, captured_at=_utc(2026, 3, 9, 8))

    respuesta = main.search_calendar(search.id, year=2026, month=3, db=session, user=user)

    assert respuesta.status_code == 200
    assert json.loads(respuesta.body) == {
        "year": 2026,
        "month": 3,
        "days": [{"day": 2, "count": 2}, {"day": 9, "count": 1}],
    }


def test_la_busqueda_de_otro_usuario_da_404(session, user):
    otro = User(username="otro", password_hash="x")
    session.add(otro)
    session.flush()
    ajena = _search(session, otro, name="ajena")

    respuesta = main.search_calendar(ajena.id, year=2026, month=12, db=session, user=user)

    assert respuesta.status_code == 404
    assert json.loads(respuesta.body) == {"error": "no existe"}


def test_un_mes_invalido_da_400(session, user):
    search = _search(session, user)

    with pytest.raises(HTTPException) as exc:
        main.search_calendar(search.id, year=2026, month=13, db=session, user=user)

    assert exc.value.status_code == 400
    assert exc.value.detail == "mes o año inválido"


def test_un_mes_no_numerico_da_400(session, user):
    search = _search(session, user)

    with pytest.raises(HTTPException) as exc:
        main.search_calendar(search.id, year=2026, month="abc", db=session, user=user)

    assert exc.value.status_code == 400
    assert exc.value.detail == "mes o año inválido"


def test_el_anio_minimo_es_uno(session, user):
    search = _search(session, user)

    respuesta = main.search_calendar(search.id, year=1, month=1, db=session, user=user)
    assert respuesta.status_code == 200
    assert json.loads(respuesta.body) == {"year": 1, "month": 1, "days": []}

    # 1969 dejó de estar fuera de rango: antes el tope inferior era 1970.
    respuesta = main.search_calendar(search.id, year="1969", month=1, db=session, user=user)
    assert respuesta.status_code == 200


@pytest.mark.parametrize("year", [10000, 0])
def test_un_anio_fuera_de_rango_da_400(session, user, year):
    search = _search(session, user)

    with pytest.raises(HTTPException) as exc:
        main.search_calendar(search.id, year=year, month=1, db=session, user=user)

    assert exc.value.status_code == 400
    assert exc.value.detail == "mes o año inválido"


def test_sin_year_ni_month_usa_el_mes_actual(session, user):
    search = _search(session, user)
    ahora = datetime.now(timezone.utc)

    respuesta = main.search_calendar(search.id, db=session, user=user)
    datos = json.loads(respuesta.body)

    assert datos["year"] == ahora.year
    assert datos["month"] == ahora.month
    assert datos["days"] == []
