"""Escalera de retroceso con memoria ante bloqueos (429, muros anti-bots).

Ver docs/modulos/backoff.md. Funciones puras sobre un estado inmutable: cada
programa guarda el `BackoffState` donde quiera (su base). Sin red y sin
dependencias, tampoco internas: el jitter se recalcula aquí a propósito.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

Rand = Callable[[], float]


@dataclass(frozen=True)
class BackoffPolicy:
    """Tabla de escalones y reglas de la escalera."""

    steps: tuple[timedelta, ...]
    jitter_ratio: float = 0.0
    reset_on_success: bool = True
    memory: timedelta | None = None

    def __post_init__(self) -> None:
        if not self.steps:
            raise ValueError(f"steps no puede estar vacío: {self.steps!r}")
        for step in self.steps:
            if step <= timedelta(0):
                raise ValueError(
                    f"escalón de steps fuera de rango: {step}; cada escalón debe ser > 0"
                )
        if not 0 <= self.jitter_ratio < 1:
            raise ValueError(
                f"jitter_ratio fuera de rango: {self.jitter_ratio}; "
                "admite 0 <= jitter_ratio < 1"
            )
        if self.memory is not None and self.memory < timedelta(0):
            raise ValueError(
                f"memory fuera de rango: {self.memory}; admite memory >= 0"
            )


@dataclass(frozen=True)
class BackoffState:
    """Nivel de la escalera y bloqueo vigente; 0 = limpio."""

    level: int = 0
    blocked_until: datetime | None = None
    last_block_at: datetime | None = None


INSTAGRAM_LADDER = BackoffPolicy(
    steps=(
        timedelta(minutes=15),
        timedelta(minutes=30),
        timedelta(minutes=60),
        timedelta(minutes=120),
        timedelta(minutes=240),
        timedelta(minutes=360),
    ),
    jitter_ratio=0.1,
    reset_on_success=False,
    memory=timedelta(hours=4),
)

STORE_LADDER = BackoffPolicy(
    steps=(
        timedelta(minutes=30),
        timedelta(minutes=60),
        timedelta(minutes=120),
        timedelta(minutes=360),
        timedelta(minutes=720),
        timedelta(minutes=1440),
    ),
    jitter_ratio=0.0,
    reset_on_success=True,
    memory=None,
)


def _check_aware(now: datetime) -> None:
    if now.tzinfo is None:
        raise ValueError("now debe llevar zona horaria (tzinfo)")


def _draw(rand: Rand) -> float:
    """Un sorteo recortado a `[0, 1]`; se llama una sola vez."""
    return min(1.0, max(0.0, rand()))


def _step_at(policy: BackoffPolicy, level: int) -> timedelta:
    """Escalón para `level`, con tope en el último."""
    return policy.steps[min(level, len(policy.steps)) - 1]


def _forget(state: BackoffState, policy: BackoffPolicy, now: datetime) -> bool:
    """Si la memoria venció: el bloqueo cuenta como el primero."""
    if policy.memory is None or state.last_block_at is None or state.level <= 0:
        return False
    previous = _step_at(policy, state.level)
    return now > state.last_block_at + 2 * previous + policy.memory


def register_block(
    state: BackoffState,
    policy: BackoffPolicy,
    now: datetime,
    rand: Rand = random.random,
    *,
    min_delay: timedelta | None = None,
) -> BackoffState:
    """Un bloqueo: aplica la memoria, sube un escalón y fija el retroceso.

    `min_delay` es la pista `Retry-After` del servidor: si se pasa, se respeta
    pero nunca por encima del último escalón, para que una cabecera desmedida no
    pare el programa días. El jitter se sortea igualmente una única vez.
    """
    _check_aware(now)
    if min_delay is not None and min_delay < timedelta(0):
        raise ValueError(f"min_delay fuera de rango: {min_delay}; admite >= 0")
    level = 0 if _forget(state, policy, now) else state.level
    level += 1
    delay = _step_at(policy, level) * (1.0 + policy.jitter_ratio * _draw(rand))
    if min_delay is not None:
        delay = max(delay, min(min_delay, policy.steps[-1]))
    return BackoffState(level=level, blocked_until=now + delay, last_block_at=now)


def register_success(state: BackoffState, policy: BackoffPolicy) -> BackoffState:
    """Un éxito: limpia del todo o solo levanta el bloqueo, según la política."""
    if policy.reset_on_success:
        return BackoffState()
    return replace(state, blocked_until=None)


def is_blocked(state: BackoffState, now: datetime) -> bool:
    """Si el bloqueo sigue vigente en `now` (en el instante exacto, no)."""
    _check_aware(now)
    return state.blocked_until is not None and state.blocked_until > now


def remaining(state: BackoffState, now: datetime) -> timedelta:
    """Lo que queda de bloqueo; cero si no hay o ya venció."""
    if is_blocked(state, now):
        return state.blocked_until - now
    return timedelta(0)


def current_step(state: BackoffState, policy: BackoffPolicy) -> timedelta | None:
    """Escalón que corresponde a `level` (sin jitter); `None` si está limpio."""
    if state.level <= 0:
        return None
    return _step_at(policy, state.level)
