"""Fault injection for chaos tests (Agent.md section 6: "fault-injection fixtures for L.*").

Production code calls ``FAULTS.check("<point>")`` at each dependency boundary. With no fault
registered (always the case outside tests) this is a dictionary lookup and returns at once.
Tests register a fault with ``FAULTS.inject(point, exc)`` or ``FAULTS.delay(point, s)`` and clear
them with ``FAULTS.clear()``. Points: ``db``, ``index``, ``semantic``, ``scorer``, ``llm``,
``screen`` (inside the screening worker, for latency faults).
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass


@dataclass(slots=True)
class _Fault:
    error: BaseException | None = None
    delay_s: float = 0.0
    remaining: int | None = None  # None = until cleared


class FaultInjector:
    def __init__(self) -> None:
        self._faults: dict[str, _Fault] = {}
        self._lock = threading.Lock()

    def inject(self, point: str, error: BaseException, *, times: int | None = None) -> None:
        with self._lock:
            self._faults[point] = _Fault(error=error, remaining=times)

    def delay(self, point: str, seconds: float, *, times: int | None = None) -> None:
        with self._lock:
            self._faults[point] = _Fault(delay_s=seconds, remaining=times)

    def clear(self, point: str | None = None) -> None:
        with self._lock:
            if point is None:
                self._faults.clear()
            else:
                self._faults.pop(point, None)

    def active(self) -> list[str]:
        with self._lock:
            return sorted(self._faults)

    def check(self, point: str) -> None:
        if not self._faults:  # fast path: production
            return
        with self._lock:
            f = self._faults.get(point)
            if f is None:
                return
            if f.remaining is not None:
                f.remaining -= 1
                if f.remaining <= 0:
                    del self._faults[point]
        if f.delay_s:
            time.sleep(f.delay_s)
        if f.error is not None:
            raise f.error


FAULTS = FaultInjector()
