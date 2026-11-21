"""Circuit breaker shared by every dependency (DB, candidate index, semantic index, scorer, LLM).

States: ``closed`` (calls pass) -> ``open`` after ``threshold`` consecutive failures (calls are
refused at once, the caller takes its fallback) -> ``half_open`` once ``cooldown_s`` has passed,
where exactly **one** probe call is let through: success closes the breaker, failure re-opens it
for another cooldown (L.10). State and transitions are exported as Prometheus metrics.

A breaker only ever makes a dependency *unavailable*; what that means for the decision is the
caller's fallback, and every fallback in this code base fails closed (Agent.md section 0.2).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

import structlog

from swift_screening.observability import metrics

log = structlog.get_logger("swift_screening.health")
STATE_VALUE = {"closed": 0, "half_open": 1, "open": 2}


class BreakerOpen(Exception):
    """The dependency's breaker is open: take the fallback without calling it."""


class CircuitBreaker:
    def __init__(
        self,
        name: str = "default",
        threshold: int = 5,
        cooldown_s: float = 30.0,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.name = name
        self.threshold = threshold
        self.cooldown_s = cooldown_s
        self._clock = clock
        self._failures = 0
        self._opened_at: float | None = None
        self._probe_in_flight = False
        self._lock = threading.Lock()
        self.opened_count = 0
        self._last_state = "closed"
        metrics.BREAKER_STATE.labels(name).set(0)

    # ------------------------------------------------------------------ state
    def _state_locked(self) -> str:
        if self._opened_at is None:
            return "closed"
        if self._clock() - self._opened_at >= self.cooldown_s:
            return "half_open"
        return "open"

    @property
    def state(self) -> str:
        with self._lock:
            return self._state_locked()

    def _transition(self, new: str) -> None:
        if new != self._last_state:
            metrics.BREAKER_TRANSITIONS.labels(self.name, new).inc()
            metrics.BREAKER_STATE.labels(self.name).set(STATE_VALUE[new])
            log.warning("breaker_transition", breaker=self.name, old=self._last_state, new=new)
            self._last_state = new

    def allow(self) -> bool:
        """True if a call may go ahead. In half-open state only one probe is admitted until it
        reports back with ``success()`` or ``failure()``."""
        with self._lock:
            st = self._state_locked()
            if st == "closed":
                return True
            if st == "open":
                return False
            if self._probe_in_flight:
                return False
            self._probe_in_flight = True
            self._transition("half_open")
            return True

    def success(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_at = None
            self._probe_in_flight = False
            self._transition("closed")

    def failure(self) -> None:
        with self._lock:
            half_open = self._state_locked() == "half_open"
            self._failures += 1
            self._probe_in_flight = False
            if half_open or self._failures >= self.threshold:
                self._opened_at = self._clock()
                self.opened_count += 1
                self._transition("open")

    def reset(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_at = None
            self._probe_in_flight = False
            self._transition("closed")

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return {
                "name": self.name,
                "state": self._state_locked(),
                "consecutive_failures": self._failures,
                "threshold": self.threshold,
                "cooldown_s": self.cooldown_s,
                "opened_count": self.opened_count,
            }


class BreakerRegistry:
    """Named breakers for the process (``BREAKERS.get("index")``)."""

    def __init__(self) -> None:
        self._breakers: dict[str, CircuitBreaker] = {}
        self._lock = threading.Lock()

    def get(self, name: str, threshold: int = 5, cooldown_s: float = 30.0) -> CircuitBreaker:
        with self._lock:
            b = self._breakers.get(name)
            if b is None:
                b = CircuitBreaker(name, threshold, cooldown_s)
                self._breakers[name] = b
            return b

    def all(self) -> list[CircuitBreaker]:
        with self._lock:
            return list(self._breakers.values())

    def reset_all(self) -> None:
        for b in self.all():
            b.reset()
