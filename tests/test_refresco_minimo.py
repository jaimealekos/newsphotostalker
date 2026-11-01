"""El refresco global no puede ir más deprisa que cada 24 horas.

El lote cada 2 horas guardado en producción cargaba a las agencias doce veces
más de lo que hacía falta (01-11-2026). El panel rechaza un intervalo menor y
el programador sube al mínimo un valor antiguo que ya estuviera guardado.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import scheduler, services
from app.database import Base
from app.models import MIN_REFRESH_HOURS, AppSettings


@pytest.fixture()
def session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


@pytest.fixture()
def reprogramado(monkeypatch):
    """Cuenta las reprogramaciones sin arrancar un planificador de verdad."""
    llamadas = []
    monkeypatch.setattr(services.scheduler, "reschedule", lambda: llamadas.append(1))
    return llamadas


def _form(every, unit):
    return {
        "photos_per_page": 60,
        "refresh_every": every,
        "refresh_unit": unit,
        "refresh_start_hour": 7,
        "refresh_start_minute": 0,
    }


@pytest.mark.parametrize("every, unit", [(2, "hours"), (23, "hours"), (1, "hours")])
def test_menos_de_24_horas_se_rechaza_y_no_se_guarda(session, reprogramado, every, unit):
    antes = services.get_app_settings(session).refresh_every
    with pytest.raises(services.RefreshTooShortError, match="24 horas"):
        services.update_app_settings(session, _form(every, unit))
    session.rollback()
    assert services.get_app_settings(session).refresh_every == antes
    assert reprogramado == []


@pytest.mark.parametrize("every, unit", [(24, "hours"), (48, "hours"), (1, "days"), (3, "days")])
def test_24_horas_o_mas_se_guarda(session, reprogramado, every, unit):
    cfg = services.update_app_settings(session, _form(every, unit))
    assert (cfg.refresh_every, cfg.refresh_unit) == (every, unit)
    assert reprogramado == [1]


def test_el_valor_por_defecto_es_el_minimo(session):
    assert services.get_app_settings(session).refresh_every == MIN_REFRESH_HOURS


def test_un_valor_antiguo_por_debajo_del_minimo_se_sube_al_programar(session, monkeypatch, caplog):
    cfg = services.get_app_settings(session)
    cfg.refresh_every, cfg.refresh_unit = 2, "hours"
    session.commit()

    @contextmanager
    def scope():
        yield session

    monkeypatch.setattr(scheduler, "session_scope", scope)
    with caplog.at_level(logging.WARNING, logger="scheduler"):
        intervalo, _, resumen = scheduler._refresh_schedule()

    assert intervalo.total_seconds() == MIN_REFRESH_HOURS * 3600
    assert "mínimo" in resumen
    assert "por debajo del mínimo" in caplog.text


def test_un_valor_valido_no_se_toca_al_programar(session, monkeypatch):
    cfg = session.get(AppSettings, 1) or services.get_app_settings(session)
    cfg.refresh_every, cfg.refresh_unit = 2, "days"
    session.commit()

    @contextmanager
    def scope():
        yield session

    monkeypatch.setattr(scheduler, "session_scope", scope)
    intervalo, _, _ = scheduler._refresh_schedule()
    assert intervalo.total_seconds() == 48 * 3600
