"""Franja horaria de silencio: pertenencia y aplazamiento.

Ver docs/modulos/quiet_hours.md. Trabaja con la hora de pared del `datetime` que
recibe y no necesita red ni dependencias. A diferencia del original, un texto mal
formado lanza `ValueError`: quien llama decide si falla abierto.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta

_TIME_RANGE_RE = re.compile(r"^(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})$")

MAX_CROSSED_WINDOWS = 3


def _bad_format(text: str) -> ValueError:
    return ValueError(
        f"franja de silencio no válida: {text!r}; "
        "formato HH:MM-HH:MM, por ejemplo 02:00-07:00"
    )


@dataclass(frozen=True)
class QuietHours:
    """Franja `[start, end)`; si `start > end` cruza medianoche."""

    start: time
    end: time

    @classmethod
    def parse(cls, text: str) -> "QuietHours | None":
        """`"02:00-07:00"` -> franja. Vacío o inicio igual a fin -> `None`."""
        clean = text.strip()
        if not clean:
            return None
        match = _TIME_RANGE_RE.match(clean)
        if not match:
            raise _bad_format(text)
        try:
            start = time(int(match.group(1)), int(match.group(2)))
            end = time(int(match.group(3)), int(match.group(4)))
        except ValueError:
            raise _bad_format(text) from None
        if start == end:
            return None
        return cls(start, end)

    def contains(self, moment: datetime) -> bool:
        """`moment` cae dentro de la franja, ventana `[start, end)`."""
        t = moment.time()
        if self.start < self.end:
            return self.start <= t < self.end
        return t >= self.start or t < self.end

    def end_after(self, moment: datetime) -> datetime:
        """Instante en que termina la franja que contiene `moment`.

        Conserva la zona de `moment` y deja segundos y microsegundos a cero.
        """
        if not self.contains(moment):
            raise ValueError(
                f"{moment} no está dentro de la franja {self.start}-{self.end}"
            )
        end_today = moment.replace(
            hour=self.end.hour, minute=self.end.minute, second=0, microsecond=0
        )
        if self.start < self.end:
            return end_today
        if moment.time() >= self.start:
            return end_today + timedelta(days=1)
        return end_today

    def start_before(self, moment: datetime) -> datetime:
        """Instante en que empezó la franja que contiene `moment`.

        Conserva la zona de `moment` y deja segundos y microsegundos a cero.
        """
        if not self.contains(moment):
            raise ValueError(
                f"{moment} no está dentro de la franja {self.start}-{self.end}"
            )
        start_today = moment.replace(
            hour=self.start.hour, minute=self.start.minute, second=0, microsecond=0
        )
        if self.start < self.end:
            return start_today
        if moment.time() < self.end:
            return start_today - timedelta(days=1)
        return start_today

    def end_before(self, moment: datetime) -> datetime:
        """Instante en que terminó la última franja anterior a `moment`.

        `moment` debe estar fuera de la franja; justo en el fin devuelve ese mismo
        instante. Conserva la zona de `moment` y deja segundos y microsegundos a cero.
        """
        if self.contains(moment):
            raise ValueError(
                f"{moment} está dentro de la franja {self.start}-{self.end}"
            )
        end_today = moment.replace(
            hour=self.end.hour, minute=self.end.minute, second=0, microsecond=0
        )
        if moment.time() >= self.end:
            return end_today
        return end_today - timedelta(days=1)

    def postpone(self, target: datetime) -> datetime:
        """Mueve `target` al fin de cada franja de silencio que lo contenga."""
        crossed = 0
        while self.contains(target):
            target = self.end_after(target)
            crossed += 1
            if crossed > MAX_CROSSED_WINDOWS:
                raise ValueError(
                    f"franja de silencio {self.start}-{self.end}: "
                    f"se superaron {MAX_CROSSED_WINDOWS} franjas"
                )
        return target
