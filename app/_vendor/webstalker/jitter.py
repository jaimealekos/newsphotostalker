"""Jitter de intervalos y huecos: que el tráfico no sea un metrónomo.

Ver docs/modulos/jitter.md. Sin red y sin dependencias: el azar entra siempre
inyectado como `rand`, que devuelve un número en `[0, 1)`.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from datetime import timedelta

Rand = Callable[[], float]


def _draw(rand: Rand) -> float:
    """Un sorteo recortado a `[0, 1]`: un `rand` rebelde no descuadra la espera."""
    return min(1.0, max(0.0, rand()))


def _check_ratio(ratio: float) -> None:
    if not 0 <= ratio < 1:
        raise ValueError(
            f"ratio de jitter fuera de rango: {ratio}; admite 0 <= ratio < 1"
        )


def _check_interval(interval: timedelta) -> None:
    if interval < timedelta(0):
        raise ValueError(f"intervalo negativo: {interval}")


def jitter_down(interval: timedelta, ratio: float, rand: Rand = random.random) -> timedelta:
    """Intervalo `*(1 - ratio * u)`: nunca mayor que `interval`."""
    _check_ratio(ratio)
    _check_interval(interval)
    return interval * (1.0 - ratio * _draw(rand))


def jitter_symmetric(
    interval: timedelta, ratio: float, rand: Rand = random.random
) -> timedelta:
    """Intervalo `*(1 + ratio * (2u - 1))`: entre `*(1-ratio)` y `*(1+ratio)`."""
    _check_ratio(ratio)
    _check_interval(interval)
    return interval * (1.0 + ratio * (2.0 * _draw(rand) - 1.0))


def jitter_up(interval: timedelta, ratio: float, rand: Rand = random.random) -> timedelta:
    """Intervalo `*(1 + ratio * u)`: nunca menor que `interval`."""
    _check_ratio(ratio)
    _check_interval(interval)
    return interval * (1.0 + ratio * _draw(rand))


def spread_gap(base_s: float, spread_s: float, rand: Rand = random.random) -> float:
    """Segundos `base_s + spread_s * u`: el hueco de cortesía entre peticiones."""
    if base_s < 0:
        raise ValueError(f"base_s fuera de rango: {base_s}; admite >= 0")
    if spread_s < 0:
        raise ValueError(f"spread_s fuera de rango: {spread_s}; admite >= 0")
    return base_s + spread_s * _draw(rand)
