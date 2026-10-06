"""Próxima ejecución de un trabajo periódico y detección de latido caducado.

Ver docs/modulos/schedule.md. Sin red y sin dependencias: el instante (`now`), el
azar (`rand`) y el retroceso (`blocked_until`) entran inyectados. El silencio se
evalúa sobre la hora de pared de `target`, así que `now` debe venir en la zona
local de quien llama.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta

from .jitter import Rand, jitter_down, jitter_symmetric
from .quiet_hours import QuietHours


def _check_aware(moment: datetime, name: str = "now") -> None:
    if moment.tzinfo is None:
        raise ValueError(f"{name} debe llevar zona horaria (tzinfo)")


def next_run_at(
    now: datetime,
    interval: timedelta,
    *,
    jitter_ratio: float = 0.0,
    symmetric: bool = False,
    rand: Rand = random.random,
    quiet: QuietHours | None = None,
    blocked_until: datetime | None = None,
    advance_spread: timedelta | None = None,
) -> datetime:
    """Instante en que debe volver a correr un trabajo periódico.

    El retroceso manda sobre el intervalo: si `blocked_until` sigue en el futuro,
    vence tal cual y no se sortea ni se aplica el silencio. Sin retroceso se
    aplica el jitter (hacia abajo por defecto) y, si hay `quiet`, se pospone al
    fin de la franja. Con `advance_spread` el trabajo se adelanta al azar dentro
    de `[start - advance_spread, start)` en vez de posponerse.
    """
    _check_aware(now)
    if blocked_until is not None:
        _check_aware(blocked_until, "blocked_until")
        if blocked_until > now:
            return blocked_until
    if advance_spread is not None and advance_spread < timedelta(0):
        raise ValueError(
            f"advance_spread fuera de rango: {advance_spread}; admite >= 0"
        )
    step = (
        jitter_symmetric(interval, jitter_ratio, rand)
        if symmetric
        else jitter_down(interval, jitter_ratio, rand)
    )
    target = now + step
    if quiet is not None and quiet.contains(target):
        if advance_spread is None:
            target = quiet.postpone(target)
        else:
            start = quiet.start_before(target)
            target = max(now, start - advance_spread * rand())
            if quiet.contains(target):
                # Con rand()==0 el candidato cae justo en `start`, que está
                # dentro; retrocedemos un segundo para no caer nunca en la franja.
                target = start - timedelta(seconds=1)
    return target


def is_stale(
    last_beat: datetime | None,
    now: datetime,
    interval: timedelta,
    grace_factor: float = 2.0,
) -> bool:
    """¿Está caducado el latido? Sin latido o con retraso mayor que la tolerancia."""
    _check_aware(now)
    if interval <= timedelta(0):
        raise ValueError(f"intervalo fuera de rango: {interval}; admite > 0")
    if grace_factor <= 0:
        raise ValueError(f"grace_factor fuera de rango: {grace_factor}; admite > 0")
    if last_beat is None:
        return True
    _check_aware(last_beat, "last_beat")
    return now - last_beat > interval * grace_factor
