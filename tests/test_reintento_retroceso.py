"""Reintento de las búsquedas en error cuando vence el retroceso de su agencia.

El lote global corre una vez al día; si una agencia HTTP entra en retroceso a
mitad de lote, sus búsquedas siguientes fallan al instante. Un reintento único
programado al vencer el retroceso evita perder el día entero, con tope de tres
encadenados y sin pisar el próximo refresco global.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import scheduler
from app.database import Base
from app.ingest import agency_backoff, runner
from app.ingest.runner import RunResult
from app.models import Search

HASTA = datetime(2026, 9, 30, 12, 0, tzinfo=timezone.utc)


class _Sched:
    def __init__(self, refresco=None):
        self.jobs: list[dict] = []
        self.refresco = refresco

    def add_job(self, funcion, **kwargs):
        self.jobs.append({"funcion": funcion, **kwargs})

    def get_job(self, job_id):
        if job_id == scheduler.REFRESH_JOB_ID:
            return self.refresco
        return None


def _prepara_scheduler(monkeypatch, refresco=None):
    sched = _Sched(refresco)
    monkeypatch.setattr(scheduler, "get_scheduler", lambda: sched)
    return sched


# --- _programa_reintentos ---------------------------------------------------


def test_agencia_en_retroceso_con_errores_programa_reintento(monkeypatch, caplog):
    sched = _prepara_scheduler(monkeypatch)
    monkeypatch.setattr(
        agency_backoff, "blocked_until",
        lambda agencia, ahora: HASTA if agencia == "ap" else None,
    )
    resultados = [
        RunResult(1, "error", agency="ap"),
        RunResult(2, "ok", agency="ap"),
        RunResult(3, "error", agency="ap"),
    ]

    with caplog.at_level(logging.INFO):
        scheduler._programa_reintentos(resultados, 1)

    assert len(sched.jobs) == 1
    job = sched.jobs[0]
    assert job["funcion"] is scheduler._reintento_job
    assert job["trigger"] == "date"
    assert job["run_date"] == HASTA + timedelta(minutes=2)
    assert job["id"] == "retry-ap"
    assert job["replace_existing"] is True
    assert job["misfire_grace_time"] == 300
    assert job["args"] == [[1, 3], 2]
    assert "ap: reintento 1/3 de 2 búsquedas programado para" in caplog.text
    assert "(tras retroceso)" in caplog.text


def test_agencia_sin_retroceso_no_programa_nada(monkeypatch):
    sched = _prepara_scheduler(monkeypatch)
    monkeypatch.setattr(agency_backoff, "blocked_until", lambda agencia, ahora: None)
    resultados = [RunResult(1, "error", agency="ap")]

    scheduler._programa_reintentos(resultados, 1)

    assert sched.jobs == []


def test_todo_ok_no_programa_nada(monkeypatch):
    sched = _prepara_scheduler(monkeypatch)
    llamadas: list[str] = []
    monkeypatch.setattr(
        agency_backoff, "blocked_until",
        lambda agencia, ahora: llamadas.append(agencia) or HASTA,
    )
    resultados = [RunResult(1, "ok", agency="ap"), RunResult(2, "ok", agency="getty")]

    scheduler._programa_reintentos(resultados, 1)

    assert sched.jobs == []
    assert llamadas == []


def test_tope_de_reintentos_alcanzado_no_programa(monkeypatch, caplog):
    sched = _prepara_scheduler(monkeypatch)
    monkeypatch.setattr(agency_backoff, "blocked_until", lambda agencia, ahora: HASTA)
    resultados = [RunResult(1, "error", agency="ap")]

    with caplog.at_level(logging.INFO):
        scheduler._programa_reintentos(resultados, scheduler.REINTENTOS_MAX + 1)

    assert sched.jobs == []
    assert "tope" in caplog.text


def test_reintento_posterior_al_proximo_refresco_no_se_programa(monkeypatch, caplog):
    refresco = SimpleNamespace(next_run_time=HASTA + timedelta(minutes=2))
    sched = _prepara_scheduler(monkeypatch, refresco)
    monkeypatch.setattr(agency_backoff, "blocked_until", lambda agencia, ahora: HASTA)
    resultados = [RunResult(1, "error", agency="ap")]

    with caplog.at_level(logging.INFO):
        scheduler._programa_reintentos(resultados, 1)

    assert sched.jobs == []
    assert "descartado" in caplog.text


def test_sin_trabajo_de_refresco_se_calcula_el_slot(monkeypatch, caplog):
    """Dentro del lote, el refresco ya disparado no está en el planificador:
    la guarda calcula el slot siguiente en vez de darlo por inexistente."""
    sched = _prepara_scheduler(monkeypatch, refresco=None)
    monkeypatch.setattr(agency_backoff, "blocked_until", lambda agencia, ahora: HASTA)
    monkeypatch.setattr(scheduler, "_refresh_schedule", lambda: (timedelta(hours=24), None, ""))
    monkeypatch.setattr(scheduler, "_next_slot", lambda ahora, anchor, interval: HASTA)
    monkeypatch.setattr(scheduler, "_jitter_minutos", lambda minutos, interval: 0)
    monkeypatch.setattr(scheduler, "get_settings", lambda: SimpleNamespace(refresh_jitter_minutes=0))

    with caplog.at_level(logging.INFO):
        scheduler._programa_reintentos([RunResult(1, "error", agency="getty")], 1)

    assert sched.jobs == []
    assert "descartado" in caplog.text


def test_dos_agencias_programan_dos_trabajos(monkeypatch):
    sched = _prepara_scheduler(monkeypatch)
    hasta_getty = HASTA + timedelta(minutes=30)
    monkeypatch.setattr(
        agency_backoff, "blocked_until",
        lambda agencia, ahora: hasta_getty if agencia == "getty" else HASTA,
    )
    resultados = [
        RunResult(1, "error", agency="ap"),
        RunResult(2, "error", agency="getty"),
        RunResult(3, "error", agency="getty"),
    ]

    scheduler._programa_reintentos(resultados, 1)

    assert sorted(job["id"] for job in sched.jobs) == ["retry-ap", "retry-getty"]
    por_id = {job["id"]: job for job in sched.jobs}
    assert por_id["retry-ap"]["run_date"] == HASTA + timedelta(minutes=2)
    assert por_id["retry-getty"]["run_date"] == hasta_getty + timedelta(minutes=2)
    assert por_id["retry-getty"]["args"] == [[2, 3], 2]


def test_el_reintento_corre_run_selected_y_encadena_el_siguiente(monkeypatch):
    resultados = [RunResult(1, "ok", agency="ap")]
    llamadas: list[tuple] = []
    monkeypatch.setattr(scheduler, "run_selected", lambda ids, avisa=True: llamadas.append(("run", ids, avisa)) or resultados)
    monkeypatch.setattr(
        scheduler, "_programa_reintentos",
        lambda res, intento: llamadas.append(("programa", res, intento)),
    )

    scheduler._reintento_job([1, 3], 2)

    assert llamadas == [("run", [1, 3], False), ("programa", resultados, 2)]


def test_una_excepcion_al_programar_no_tumba_el_lote(monkeypatch, caplog):
    def _revienta():
        raise RuntimeError("sin planificador")

    monkeypatch.setattr(scheduler, "get_scheduler", _revienta)
    monkeypatch.setattr(agency_backoff, "blocked_until", lambda agencia, ahora: HASTA)

    with caplog.at_level(logging.ERROR):
        scheduler._programa_reintentos([RunResult(1, "error", agency="ap")], 1)

    assert "no se pudieron programar los reintentos" in caplog.text


# --- run_selected -----------------------------------------------------------


def test_run_selected_ignora_busquedas_deshabilitadas(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Sesion = sessionmaker(bind=engine)

    @contextmanager
    def scope():
        session = Sesion()
        try:
            yield session
            session.commit()
        finally:
            session.close()

    with scope() as session:
        session.add(Search(id=1, name="a", agency="ap", kind="text", query="x"))
        session.add(Search(id=2, name="b", agency="ap", kind="text", query="y", enabled=False))
        session.add(Search(id=3, name="c", agency="getty", kind="text", query="z"))
        session.commit()

    monkeypatch.setattr(runner, "session_scope", scope)
    registro = {"llamadas": [], "avisos": []}

    def _run_search_doble(sid, limit=100, **kw):
        registro["llamadas"].append((sid, limit, kw))
        return RunResult(sid, "ok")

    monkeypatch.setattr(runner, "run_search", _run_search_doble)
    monkeypatch.setattr(runner, "_avisa_del_lote", lambda res: registro["avisos"].append(res))

    resultados = runner.run_selected([1, 2, 3, 99])

    assert sorted(r.search_id for r in resultados) == [1, 3]
    assert {r.search_id: r.agency for r in resultados} == {1: "ap", 3: "getty"}
    assert sorted(sid for sid, _, _ in registro["llamadas"]) == [1, 3]
    assert all(kw.get("avisa") is False for _, _, kw in registro["llamadas"])
    assert len(registro["avisos"]) == 1
