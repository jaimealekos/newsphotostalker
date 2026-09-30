"""Reintento de operaciones transitorias con retardo exponencial y jitter.

Ver docs/modulos/retry.md. Versión síncrona y asíncrona; sin red y sin
dependencias. Reloj, sueño y azar se inyectan siempre como parámetros: `sleep`
es `time.sleep` o `asyncio.sleep` según la variante, y `rand` devuelve un número
en `[0, 1)`.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TypeVar

T = TypeVar("T")
Rand = Callable[[], float]


@dataclass(frozen=True)
class RetryPolicy:
    """Cuántos intentos, cuánto se espera entre ellos y con qué jitter."""

    attempts: int
    base_delay_s: float
    factor: float = 2.0
    jitter_ratio: float = 0.0

    def __post_init__(self) -> None:
        if self.attempts < 1:
            raise ValueError(f"attempts fuera de rango: {self.attempts}; admite >= 1")
        if self.base_delay_s < 0:
            raise ValueError(
                f"base_delay_s fuera de rango: {self.base_delay_s}; admite >= 0"
            )
        if self.factor < 1:
            raise ValueError(f"factor fuera de rango: {self.factor}; admite >= 1")
        if not 0 <= self.jitter_ratio < 1:
            raise ValueError(
                f"jitter_ratio fuera de rango: {self.jitter_ratio}; "
                "admite 0 <= jitter_ratio < 1"
            )


def _draw(rand: Rand) -> float:
    """Un sorteo recortado a `[0, 1]`; se llama una sola vez por espera."""
    return min(1.0, max(0.0, rand()))


def retry_delays(policy: RetryPolicy, rand: Rand = random.random) -> list[float]:
    """Las `attempts - 1` esperas: `base · factor**i`, alargadas hasta `jitter`."""
    return [
        policy.base_delay_s * policy.factor**i * (1.0 + policy.jitter_ratio * _draw(rand))
        for i in range(policy.attempts - 1)
    ]


def _should_retry(
    attempt: int,
    policy: RetryPolicy,
    exc: Exception,
    is_retryable: Callable[[Exception], bool],
) -> bool:
    """Si toca reintentar: quedan intentos y el fallo es pasajero.

    En el último intento no se consulta `is_retryable`: la excepción sube tal
    cual y no hace falta clasificarla.
    """
    return attempt < policy.attempts and is_retryable(exc)


def retry_call(
    fn: Callable[[], T],
    policy: RetryPolicy,
    *,
    is_retryable: Callable[[Exception], bool],
    sleep: Callable[[float], None] = time.sleep,
    rand: Rand = random.random,
    on_retry: Callable[[int, Exception, float], None] | None = None,
) -> T:
    """Llama a `fn` y reintenta los fallos pasajeros según la política.

    Las esperas se calculan al principio (así `rand` se llama `attempts - 1`
    veces aunque se salga antes). Solo se capturan subclases de `Exception`:
    `KeyboardInterrupt`, `SystemExit` y `asyncio.CancelledError` atraviesan.
    """
    delays = retry_delays(policy, rand)
    for attempt in range(1, policy.attempts + 1):
        try:
            return fn()
        except Exception as exc:
            if not _should_retry(attempt, policy, exc, is_retryable):
                raise
            delay = delays[attempt - 1]
            if on_retry is not None:
                on_retry(attempt, exc, delay)
            sleep(delay)


async def retry_call_async(
    fn: Callable[[], Awaitable[T]],
    policy: RetryPolicy,
    *,
    is_retryable: Callable[[Exception], bool],
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    rand: Rand = random.random,
    on_retry: Callable[[int, Exception, float], None] | None = None,
) -> T:
    """Como `retry_call`, pero con `await fn()` y `await sleep(espera)`."""
    delays = retry_delays(policy, rand)
    for attempt in range(1, policy.attempts + 1):
        try:
            return await fn()
        except Exception as exc:
            if not _should_retry(attempt, policy, exc, is_retryable):
                raise
            delay = delays[attempt - 1]
            if on_retry is not None:
                on_retry(attempt, exc, delay)
            await sleep(delay)
