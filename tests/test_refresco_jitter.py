"""El refresco global se adelanta al azar, pero nunca se retrasa.

Antes el trigger ``interval`` disparaba siempre en la rejilla exacta (06:00,
18:00…). Ahora el trabajo es un disparo único que se reprograma en cadena, y el
disparo se adelanta hasta ``refresh_jitter_minutes`` minutos (solo hacia antes:
las fotos no llegan más tarde de lo que espera el dueño).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app import config, scheduler

ANCLA = datetime(2026, 9, 30, 6, 0)


# --- _next_slot: función pura ----------------------------------------------


def test_antes_del_ancla_el_siguiente_slot_es_el_ancla():
    assert scheduler._next_slot(datetime(2026, 9, 30, 5, 0), ANCLA, timedelta(hours=12)) == ANCLA


def test_justo_en_el_slot_da_el_siguiente():
    assert scheduler._next_slot(ANCLA, ANCLA, timedelta(hours=12)) == datetime(2026, 9, 30, 18, 0)


def test_saltando_varios_intervalos():
    assert scheduler._next_slot(
        datetime(2026, 9, 30, 19, 0), ANCLA, timedelta(hours=12)
    ) == datetime(2026, 10, 1, 6, 0)


def test_intervalos_en_dias():
    assert scheduler._next_slot(
        datetime(2026, 9, 30, 7, 0), ANCLA, timedelta(days=1)
    ) == datetime(2026, 10, 1, 6, 0)


# --- _program_next_refresh ---------------------------------------------------


@pytest.fixture()
def capturado(monkeypatch):
    datos: dict = {}

    class _Sched:
        def add_job(self, funcion, **kwargs):
            datos["funcion"] = funcion
            datos.update(kwargs)

    monkeypatch.setattr(scheduler, "get_scheduler", lambda: _Sched())
    monkeypatch.setattr(
        scheduler, "_refresh_schedule", lambda: (timedelta(hours=12), ANCLA, "cada 12 h")
    )
    return datos


def _con_jitter(monkeypatch, minutos):
    monkeypatch.setattr(
        scheduler, "get_settings", lambda: SimpleNamespace(refresh_jitter_minutes=minutos)
    )


def test_el_disparo_se_adelanta_hasta_el_maximo(capturado, monkeypatch):
    _con_jitter(monkeypatch, 20)

    scheduler._program_next_refresh(datetime(2026, 9, 30, 7, 0), rand=lambda: 1.0)

    assert capturado["trigger"] == "date"
    assert capturado["id"] == scheduler.REFRESH_JOB_ID
    assert capturado["run_date"] == datetime(2026, 9, 30, 18, 0) - timedelta(minutes=20)


def test_con_jitter_apagado_va_al_slot_exacto(capturado, monkeypatch):
    _con_jitter(monkeypatch, 0)

    scheduler._program_next_refresh(datetime(2026, 9, 30, 7, 0), rand=lambda: 0.99)

    assert capturado["run_date"] == datetime(2026, 9, 30, 18, 0)


def test_si_el_adelanto_cae_en_el_pasado_dispara_en_el_slot(capturado, monkeypatch):
    """Justo por fuera de la ventana de jitter, el adelanto máximo aún queda a
    menos de 60 s: se dispara en el slot exacto, no en el pasado."""
    _con_jitter(monkeypatch, 20)

    scheduler._program_next_refresh(datetime(2026, 9, 30, 17, 39, 30), rand=lambda: 1.0)

    assert capturado["run_date"] == datetime(2026, 9, 30, 18, 0)


def test_tras_un_disparo_adelantado_no_se_repite_el_mismo_slot(capturado, monkeypatch):
    """El disparo se adelanta, así que al reprogramar desde ``now`` el slot
    siguiente sería el MISMO (18:00, aún en el futuro). Hay que saltarlo, pero
    SOLO cuando se reprograma tras un disparo del propio job."""
    _con_jitter(monkeypatch, 20)

    scheduler._program_next_refresh(
        datetime(2026, 9, 30, 17, 40), tras_disparo=True, rand=lambda: 1.0
    )

    assert capturado["run_date"] == datetime(2026, 10, 1, 6, 0) - timedelta(minutes=20)


def test_reschedule_a_diez_minutos_de_un_slot_no_lo_pierde(capturado, monkeypatch):
    """Desde ``reschedule()`` (arranque o cambio de ajustes) NO se salta el slot:
    un arranque a las 17:50 no puede perder el refresco de las 18:00."""
    _con_jitter(monkeypatch, 20)

    scheduler._program_next_refresh(datetime(2026, 9, 30, 17, 50), rand=lambda: 0.4)

    # 18:00 menos 20*0.4 = 8 min de adelanto -> 17:52, no el día siguiente.
    assert capturado["run_date"] == datetime(2026, 9, 30, 17, 52)


def test_tras_correr_el_trabajo_queda_programado_el_siguiente(monkeypatch, capturado):
    _con_jitter(monkeypatch, 0)
    monkeypatch.setattr(scheduler, "run_all_enabled", lambda: [])
    monkeypatch.setattr("app.ingest.keepalive.revisa_atraso", lambda: None)

    scheduler._run_all_job()

    assert capturado["id"] == scheduler.REFRESH_JOB_ID
    assert capturado["trigger"] == "date"


def test_aunque_el_lote_reviente_se_reprograma(monkeypatch, capturado):
    _con_jitter(monkeypatch, 0)
    monkeypatch.setattr(
        scheduler, "run_all_enabled", lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    monkeypatch.setattr("app.ingest.keepalive.revisa_atraso", lambda: None)

    scheduler._run_all_job()  # no propaga: el finally reprograma

    assert capturado["id"] == scheduler.REFRESH_JOB_ID


def test_run_all_now_no_reprograma_la_cadena(monkeypatch, capturado):
    """El botón «actualizar todas ahora» corre el lote, pero no mueve la cadena:
    solo el trabajo programado se reprograma en su finally."""
    _con_jitter(monkeypatch, 0)
    monkeypatch.setattr(scheduler, "run_all_enabled", lambda: [])
    monkeypatch.setattr("app.ingest.keepalive.revisa_atraso", lambda: None)
    reprogramaciones: list = []
    monkeypatch.setattr(
        scheduler, "_program_next_refresh", lambda *a, **k: reprogramaciones.append(k)
    )

    scheduler.run_all_now()
    assert capturado["funcion"] is scheduler._run_all_body
    capturado["funcion"]()  # el lote, que NO debe reprogramar

    assert reprogramaciones == []


# --- ancla fija de la rejilla ------------------------------------------------


def test_el_ancla_es_una_fecha_fija():
    """Una cadencia que no divide 24 h no puede reiniciar la rejilla cada día."""
    assert scheduler._anchor(6, 0) == datetime(2026, 1, 1, 6, 0)
    assert scheduler._anchor(23, 59).hour == 23


# --- acotado del jitter al intervalo -----------------------------------------


def test_el_jitter_igual_al_intervalo_se_acota_a_la_mitad(caplog):
    with caplog.at_level(logging.WARNING):
        assert scheduler._jitter_minutos(60, timedelta(hours=1)) == 30
    assert "no es menor que el intervalo" in caplog.text


def test_el_jitter_menor_que_el_intervalo_no_se_toca():
    assert scheduler._jitter_minutos(59, timedelta(hours=1)) == 59


def test_un_jitter_mayor_que_el_intervalo_se_acota_al_programar(capturado, monkeypatch, caplog):
    _con_jitter(monkeypatch, 90)
    monkeypatch.setattr(
        scheduler, "_refresh_schedule", lambda: (timedelta(hours=1), ANCLA, "cada 1 h")
    )

    with caplog.at_level(logging.WARNING):
        scheduler._program_next_refresh(datetime(2026, 9, 30, 7, 0), rand=lambda: 1.0)

    # 60 min de intervalo -> mitad = 30 min; slot = 08:00 -> 07:30.
    assert capturado["run_date"] == datetime(2026, 9, 30, 7, 30)
    assert "no es menor que el intervalo" in caplog.text


# --- validación de la config -------------------------------------------------


def test_el_default_son_veinte_minutos():
    assert config.Settings().refresh_jitter_minutes == 20


def test_valores_validos():
    assert config._refresh_jitter_minutes(None) == 20
    assert config._refresh_jitter_minutes(0) == 0
    assert config._refresh_jitter_minutes("15") == 15


def test_un_valor_negativo_es_error():
    with pytest.raises(ValueError, match="fuera de rango"):
        config._refresh_jitter_minutes(-1)


def test_un_valor_no_entero_es_error():
    with pytest.raises(ValueError, match="no es un entero"):
        config._refresh_jitter_minutes("mucho")
