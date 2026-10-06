"""Hueco mínimo con jitter entre peticiones a una misma clave.

Ver docs/modulos/pacer.md. Sin red y sin dependencias: reloj, azar y sueño se
inyectan siempre como parámetros. El estado vive en memoria y las claves son
independientes entre sí. No es seguro entre hilos.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager

from .jitter import Rand, spread_gap


class Pacer:
    """Hueco mínimo por clave, ensanchado al azar para no ser un metrónomo."""

    def __init__(
        self,
        gap_s: float,
        spread_s: float = 0.0,
        *,
        clock: Callable[[], float] = time.monotonic,
        rand: Rand = random.random,
    ) -> None:
        if gap_s < 0:
            raise ValueError(f"gap_s debe ser >= 0: {gap_s}")
        if spread_s < 0:
            raise ValueError(f"spread_s debe ser >= 0: {spread_s}")
        self._gap_s = gap_s
        self._spread_s = spread_s
        self._clock = clock
        self._rand = rand
        self._last: dict[str, tuple[float, float]] = {}

    def wait_time(self, key: str) -> float:
        """Segundos que faltan para poder pedir a `key` (0.0 si no hay marca)."""
        marked = self._last.get(key)
        if marked is None:
            return 0.0
        last, gap = marked
        return max(0.0, gap - (self._clock() - last))

    def mark(self, key: str) -> None:
        """Sortea el hueco de esta petición y anota su instante para `key`."""
        self._last[key] = (
            self._clock(),
            spread_gap(self._gap_s, self._spread_s, self._rand),
        )

    @contextmanager
    def pace(
        self, key: str, sleep: Callable[[float], None] = time.sleep
    ) -> Iterator[None]:
        """Espera el hueco pendiente y marca al salir, aunque el bloque falle."""
        w = self.wait_time(key)
        if w > 0:
            sleep(w)
        try:
            yield
        finally:
            self.mark(key)

    @asynccontextmanager
    async def apace(
        self,
        key: str,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> AsyncIterator[None]:
        """Como `pace`, pero con `await sleep`."""
        w = self.wait_time(key)
        if w > 0:
            await sleep(w)
        try:
            yield
        finally:
            self.mark(key)
