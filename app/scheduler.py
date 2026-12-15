"""Scheduler — el motor de refresco de la capa 1.

Modelo GLOBAL (desde 22-jul-2026): en vez de una cadencia por búsqueda, hay un
único job "refresh-all" que ejecuta TODAS las búsquedas activas juntas, cada
``refresh_every`` (horas o días) empezando a una hora fija (``refresh_start_*``).
Todo eso se configura desde Ajustes (modelo ``AppSettings``). Sigue existiendo
``run_now(search_id)`` para refrescar UNA búsqueda al instante desde la web.

Los jobs corren en un pool de hilos; el runner serializa el acceso a la BD y al
navegador con un lock, así que los disparos solapados son seguros.
"""

from __future__ import annotations

import logging
import random
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.background import BackgroundScheduler

from ._vendor.webstalker import jitter
from .config import get_settings
from .database import session_scope
from .ingest import agency_backoff
from .ingest.runner import RunResult, run_all_enabled, run_search, run_selected
from .models import MIN_REFRESH_HOURS, AppSettings, refresh_hours

#: margen (segundos) por debajo del cual no se adelanta el disparo: pegado a
#: ``now`` no aporta nada y complica la ventana de ``misfire_grace_time``.
MARGEN_MINIMO_S = 60

#: Retraso del reintento tras un retroceso, para no golpear justo al vencer.
MARGEN_REINTENTO = timedelta(minutes=2)

#: Reintentos encadenados como máximo por agencia tras un lote.
REINTENTOS_MAX = 3

log = logging.getLogger("scheduler")

REFRESH_JOB_ID = "refresh-all"
KEEPALIVE_JOB_ID = "reuters-keepalive"

_scheduler: BackgroundScheduler | None = None


def get_scheduler() -> BackgroundScheduler:
    global _scheduler
    if _scheduler is None:
        _scheduler = BackgroundScheduler(
            job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 300}
        )
    return _scheduler


def start() -> None:
    sched = get_scheduler()
    if not sched.running:
        sched.start()
    reschedule()
    _schedule_keepalive()


def shutdown() -> None:
    global _scheduler
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
    _scheduler = None


# --- refresco global -------------------------------------------------------
def _run_all_body() -> None:
    """El lote en sí: vigilancia del keep-alive y todas las búsquedas activas.

    Separado de :func:`_run_all_job` a propósito: el «actualizar todas ahora»
    (``run_all_now``) corre EL LOTE pero no toca la cadena de reprogramación,
    que es cosa exclusiva del trabajo programado.
    """
    # Aprovechando que este trabajo SÍ se está ejecutando, se comprueba que el
    # otro —el keep-alive— también. Va ANTES del lote, y no es un detalle de
    # estilo: cada búsqueda de Reuters que sale bien marca la señal del keep-alive
    # (sesion_ejercitada), así que preguntando DESPUÉS se medía siempre el
    # instante en que la señal está más fresca, y un keep-alive que revienta en
    # cada tick no habría hecho saltar nunca la alarma. Medido antes, lo que se
    # mira es la señal que dejó el ciclo anterior: si el keep-alive no ha pasado
    # por ahí, se nota. Va en su propio try: es vigilancia, no ingesta, y nunca
    # debe tumbar el refresco.
    try:
        from .ingest.keepalive import revisa_atraso

        revisa_atraso()
    except Exception:  # noqa: BLE001
        log.exception("la vigilancia del keep-alive falló")

    try:
        results = run_all_enabled()
        oks = sum(1 for r in results if r.status != "error")
        log.info("refresh-all: %s búsquedas (%s ok)", len(results), oks)
        _programa_reintentos(results, 1)
    except Exception:  # noqa: BLE001
        log.exception("refresh-all crashed")



# --- reintento tras retroceso ----------------------------------------------
def _reintento_job(search_ids: list[int], siguiente_intento: int) -> None:
    """Corre las búsquedas en error y encadena el siguiente reintento."""
    try:
        resultados = run_selected(search_ids, avisa=False)
    except Exception:  # noqa: BLE001
        log.exception("el reintento programado de las búsquedas %s reventó", search_ids)
        return
    _programa_reintentos(resultados, siguiente_intento)


def _proximo_refresco() -> datetime | None:
    """Próximo disparo del refresco global, aware.

    Dentro de ``_run_all_job`` el trabajo ya disparado no existe todavía (se
    reprograma en su ``finally``), así que sin él se calcula el slot de la
    rejilla menos la ventana de jitter, que solo adelanta el disparo.
    """
    trabajo = get_scheduler().get_job(REFRESH_JOB_ID)
    proximo = getattr(trabajo, "next_run_time", None)
    if proximo is not None:
        return proximo
    interval, anchor, _ = _refresh_schedule()
    slot = _next_slot(datetime.now(), anchor, interval)
    jitter_min = _jitter_minutos(get_settings().refresh_jitter_minutes, interval)
    return (slot - timedelta(minutes=jitter_min)).astimezone()


def _programa_reintentos(resultados: list[RunResult], intento: int) -> None:
    """Programa un reintento único por agencia en retroceso con búsquedas en error.

    Cada reintento vuelve a llamar aquí con ``intento + 1``; nunca pasa de
    ``REINTENTOS_MAX`` ni se adelanta al próximo refresco global. Ningún fallo
    de esta función puede tumbar el lote que la llama.
    """
    try:
        ahora = datetime.now(timezone.utc)
        errores: dict[str, list[int]] = {}
        for resultado in resultados:
            if resultado.status == "error" and resultado.agency:
                errores.setdefault(resultado.agency, []).append(resultado.search_id)
        if not errores:
            return

        sched = get_scheduler()
        for agencia, search_ids in errores.items():
            if intento > REINTENTOS_MAX:
                log.info(
                    "%s: reintento descartado: tope de %s reintentos alcanzado",
                    agencia, REINTENTOS_MAX,
                )
                continue
            hasta = agency_backoff.blocked_until(agencia, ahora)
            if hasta is None:
                continue
            run_date = hasta + MARGEN_REINTENTO
            proximo = _proximo_refresco()
            if proximo is not None and run_date >= proximo:
                log.info(
                    "%s: reintento descartado: el refresco global llega antes (%s)",
                    agencia, proximo,
                )
                continue
            sched.add_job(
                _reintento_job,
                trigger="date",
                run_date=run_date,
                args=[search_ids, intento + 1],
                id=f"retry-{agencia}",
                replace_existing=True,
                misfire_grace_time=300,
            )
            log.info(
                "%s: reintento %s/%s de %d búsquedas programado para %s (tras retroceso)",
                agencia,
                intento,
                REINTENTOS_MAX,
                len(search_ids),
                run_date.astimezone().strftime("%H:%M"),
            )
    except Exception:  # noqa: BLE001
        log.exception("no se pudieron programar los reintentos tras retroceso")


def _run_all_job() -> None:
    """Trabajo programado: corre el lote y reprograma la cadena, pase lo que pase."""
    try:
        _run_all_body()
    finally:
        # El trigger es un disparo único: la cadena la mantiene solo este
        # reprogramado, que va en el finally para que un lote que reviente
        # tampoco deje el refresco sin futuro. ``tras_disparo=True`` salta el
        # slot que acaba de sonar (el adelanto lo dejó dentro de la ventana).
        try:
            _program_next_refresh(tras_disparo=True)
        except Exception:  # noqa: BLE001
            log.exception("no se pudo reprogramar el refresco global")


def _next_slot(now: datetime, anchor: datetime, interval: timedelta) -> datetime:
    """Primer instante de la rejilla ``ancla + n·intervalo`` posterior a ``now``.

    Función pura, con hora local naive como el resto del planificador.
    """
    if now < anchor:
        return anchor
    saltos = (now - anchor) // interval + 1
    return anchor + saltos * interval


def _refresh_schedule() -> tuple[timedelta, datetime, str]:
    """(intervalo, ancla, resumen) del refresco global, leídos de AppSettings."""
    with session_scope() as session:
        cfg = session.get(AppSettings, 1)
        every = cfg.refresh_every if cfg else MIN_REFRESH_HOURS
        unit = cfg.refresh_unit if cfg else "hours"
        hh = cfg.refresh_start_hour if cfg else 6
        mm = cfg.refresh_start_minute if cfg else 0
        resumen = cfg.refresh_summary() if cfg else "por defecto"

    horas = refresh_hours(max(1, every), unit)
    if horas < MIN_REFRESH_HOURS:
        log.warning(
            "refresco guardado cada %s h, por debajo del mínimo: se usa cada %s h; "
            "corrígelo en ajustes", horas, MIN_REFRESH_HOURS,
        )
        horas = MIN_REFRESH_HOURS
        resumen = f"cada {MIN_REFRESH_HOURS} hora(s) (mínimo), desde las {hh:02d}:{mm:02d}"
    return timedelta(hours=horas), _anchor(hh, mm), resumen


def _jitter_minutos(minutos: int, interval: timedelta) -> int:
    """Acota el jitter a menos que el intervalo; si no, a su mitad, con aviso.

    Un adelanto igual o mayor que la cadencia haría que el disparo de un slot
    cayera dentro del tramo anterior: se acota a la mitad del intervalo.
    """
    if timedelta(minutes=minutos) < interval:
        return minutos
    acotado = int(interval.total_seconds() // 120)
    log.warning(
        "refresh_jitter_minutes (%s min) no es menor que el intervalo (%s); se acota a %s min",
        minutos,
        interval,
        acotado,
    )
    return acotado


def _program_next_refresh(
    now: datetime | None = None, *, tras_disparo: bool = False, rand=random.random
) -> None:
    """Programa el próximo refresco global, en la rejilla menos el jitter.

    El jitter solo adelanta el disparo (nunca lo retrasa): las fotos no tardan
    más de lo que espera el dueño. Si el adelanto lo dejaría en el pasado o a
    menos de un minuto de ``now``, se dispara en el slot exacto.

    ``tras_disparo`` solo se activa al reprogramar desde el propio trabajo
    (``_run_all_job``): si el disparo se adelantó, el slot que acaba de sonar
    aún está en el futuro y hay que saltarlo. Desde ``reschedule()`` —arranque o
    cambio de ajustes— NO se salta: un arranque a diez minutos de un slot no
    puede perderlo.
    """
    ahora = now or datetime.now()
    interval, anchor, resumen = _refresh_schedule()
    minutos = _jitter_minutos(get_settings().refresh_jitter_minutes, interval)
    slot = _next_slot(ahora, anchor, interval)
    # Solo tras un disparo del propio job: dentro de la ventana de jitter antes
    # del slot es que acabamos de sonar POR ese slot (el disparo se adelantó),
    # así que el siguiente es el de después. Sin esto, el refresco se repetiría
    # dos veces seguidas; con esto, un arranque a las 17:50 no pierde las 18:00.
    if tras_disparo and slot - ahora <= timedelta(seconds=minutos * 60):
        slot = _next_slot(slot, anchor, interval)

    adelanto = timedelta(seconds=jitter.spread_gap(0, minutos * 60, rand))
    run_date = slot - adelanto
    if run_date - ahora < timedelta(seconds=MARGEN_MINIMO_S):
        run_date = slot

    get_scheduler().add_job(
        _run_all_job,
        trigger="date",
        run_date=run_date,
        id=REFRESH_JOB_ID,
        replace_existing=True,
        misfire_grace_time=300,
    )
    log.info("refresh-all programado para %s (%s)", run_date, resumen)


def reschedule() -> None:
    """(Re)programa el job global de refresco leyendo AppSettings."""
    _program_next_refresh()


#: Ancla FIJA de la rejilla del refresco: la misma fecha todo el año, para que
#: una cadencia que no divide 24 h (p. ej. 7 h) no reinicie la rejilla a
#: medianoche. Hora local naive, como el resto del planificador.
ANCLA_FIJA = datetime(2026, 1, 1)


def _anchor(hour: int, minute: int) -> datetime:
    return ANCLA_FIJA.replace(
        hour=max(0, min(23, hour)), minute=max(0, min(59, minute))
    )


# --- ejecución manual de UNA búsqueda --------------------------------------
def _run_job(search_id: int) -> None:
    try:
        result = run_search(search_id)
        log.info("search %s -> %s (%s)", search_id, result.status, result.message)
    except Exception:  # noqa: BLE001
        log.exception("search %s crashed", search_id)


def run_now(search_id: int) -> None:
    """Refresca una búsqueda al instante (botón ↻ de la web)."""
    sched = get_scheduler()
    sched.add_job(
        _run_job,
        trigger="date",
        run_date=datetime.now(timezone.utc),
        args=[search_id],
        id=f"run-now-{search_id}",
        replace_existing=True,
        misfire_grace_time=60,
    )


def _backfill_job(search_id: int) -> None:
    from .ingest.runner import backfill_search

    try:
        r = backfill_search(search_id)
        log.info("backfill %s -> %s (%s nuevas)", search_id, r.status, r.new_assets)
    except Exception:  # noqa: BLE001
        log.exception("backfill %s crashed", search_id)


def backfill_now(search_id: int) -> None:
    """Rellena el histórico de una búsqueda hasta su retención (botón «rellenar»)."""
    sched = get_scheduler()
    sched.add_job(
        _backfill_job,
        trigger="date",
        run_date=datetime.now(timezone.utc),
        args=[search_id],
        id=f"backfill-{search_id}",
        replace_existing=True,
        misfire_grace_time=120,
    )


def reuters_login_now(fase: str = "start") -> None:
    """Login manual de Reuters en dos pasos (botones de Ajustes).

    Va al pool de hilos porque puede esperar por el perfil: la petición web
    vuelve enseguida y el estado se consulta luego en la propia página.
    ``fase`` es "start" (abrir el navegador) o "check" (comprobar la sesión).
    """
    from .ingest import reuters_login

    trabajo = reuters_login.finish_login if fase == "check" else reuters_login.start_login
    sched = get_scheduler()
    sched.add_job(
        trabajo,
        trigger="date",
        run_date=datetime.now(timezone.utc),
        id=f"reuters-login-{fase}",
        replace_existing=True,
        misfire_grace_time=60,
    )


def run_all_now() -> None:
    """Refresca TODAS las búsquedas activas al instante (desde Ajustes).

    Corre solo el cuerpo del lote: NO reprograma la cadena. La cadena es cosa
    del trabajo programado (``_run_all_job``); un refresco manual no puede
    mover el próximo slot.
    """
    sched = get_scheduler()
    sched.add_job(
        _run_all_body,
        trigger="date",
        run_date=datetime.now(timezone.utc),
        id="refresh-all-now",
        replace_existing=True,
        misfire_grace_time=60,
    )


# --- keep-alive de la sesión de Reuters ------------------------------------
def _schedule_keepalive() -> None:
    from .config import get_settings

    sched = get_scheduler()
    mins = get_settings().reuters_keepalive_minutes
    existing = sched.get_job(KEEPALIVE_JOB_ID)
    if not mins or mins <= 0:
        if existing:
            existing.remove()
        return

    from .ingest.keepalive import keepalive_reuters, marca_senal

    sched.add_job(
        keepalive_reuters,
        trigger="interval",
        minutes=max(1, mins),
        start_date=datetime(2026, 1, 1, tzinfo=timezone.utc),
        id=KEEPALIVE_JOB_ID,
        replace_existing=True,
    )
    # El arranque cuenta como señal: a partir de aquí el keep-alive tiene su
    # intervalo para dar la suya, y el vigilante mide desde este momento. Sin
    # esto, un reinicio con el fichero de señal viejo dispararía un aviso falso.
    marca_senal(get_settings(), motivo="arranque")
    log.info("keep-alive de Reuters programado cada %s min (vigilado)", mins)
