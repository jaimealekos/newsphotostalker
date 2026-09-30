"""Tope duro de peticiones por ventana deslizante, con persistencia opcional.

Ver docs/modulos/budget.md. Cada programa decide si el estado vive solo en
memoria o en un fichero JSON (para que el tope sobreviva a reinicios). Sin red
y sin dependencias: la librería no escribe en `logging`, quien llama decide si
avisa de un `load_error`.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

DEFAULT_WINDOW_S = 3600.0


class RequestBudget:
    """Ventana deslizante de peticiones: gasta solo si caben en el tope."""

    def __init__(
        self,
        path: Path | None = None,
        *,
        window_s: float = DEFAULT_WINDOW_S,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if window_s <= 0:
            raise ValueError(f"window_s debe ser positivo: {window_s}")
        self._path = path
        self._window_s = window_s
        self._now = now
        self._marks: list[float] = []
        self.load_error: str | None = None
        if path is not None:
            self._load()

    def try_spend(self, limit: int, n: int = 1) -> bool:
        """Apunta `n` marcas si caben en el tope; si no, no apunta nada."""
        if n < 1:
            raise ValueError(f"n debe ser al menos 1: {n}")
        self._prune()
        if len(self._marks) + n > limit:
            return False
        stamp = self._timestamp()
        self._marks.extend([stamp] * n)
        self._persist()
        return True

    def available(self, limit: int) -> int:
        """Peticiones que aún caben en el tope, tras podar la ventana."""
        self._prune()
        return max(0, limit - len(self._marks))

    def spent(self) -> int:
        """Marcas vigentes en la ventana en curso, tras podar."""
        self._prune()
        return len(self._marks)

    # ------------------------------------------------------------- interno

    def _timestamp(self) -> float:
        now = self._now()
        if now.tzinfo is None:
            raise ValueError("now debe llevar zona horaria (tzinfo)")
        return now.timestamp()

    def _prune(self) -> None:
        cutoff = self._timestamp() - self._window_s
        alive = [t for t in self._marks if t > cutoff]
        if len(alive) != len(self._marks):
            self._marks = alive
            self._persist()

    def _persist(self) -> None:
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(self._path) + ".tmp")
        tmp.write_text(json.dumps({"v": 1, "spent": self._marks}), encoding="utf-8")
        os.replace(tmp, self._path)

    def _load(self) -> None:
        path = self._path
        if path is None or not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError(f"el contenido no es un objeto JSON: {data!r}")
            raw = data.get("spent", data.get("gastos"))
            if raw is None:
                raw = []
            if not isinstance(raw, list):
                raise ValueError(f"las marcas no son una lista: {raw!r}")
            if not all(
                isinstance(t, (int, float)) and not isinstance(t, bool) and math.isfinite(t)
                for t in raw
            ):
                raise ValueError(f"las marcas no son números finitos: {raw!r}")
            self._marks = [float(t) for t in raw]
        except (ValueError, TypeError, OSError) as exc:
            self._marks = []
            self.load_error = f"presupuesto ilegible en {path}: {exc}"
        self._prune()
