"""Provider-independent resilience: timeout budget, bounded retries and a circuit breaker.

``ResilientLLM`` wraps any ``LLMProvider``. It never raises anything but ``LLMUnavailable``
(callers then fall back to rules / templates) and it never logs prompts or completions, which
carry payment data.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import structlog

from swift_screening.health.breaker import CircuitBreaker as _SharedBreaker

log = structlog.get_logger("swift_screening.llm")


class LLMUnavailable(Exception):
    """No LLM is configured or reachable. Callers fall back to rule-based behaviour."""


class LLMError(Exception):
    """A provider call failed in a way that may succeed on retry (timeout, 5xx, 429)."""


@dataclass(slots=True)
class LLMCallRecord:
    """What a call did, without its content (safe to log and store)."""

    provider: str
    purpose: str
    prompt_version: str
    ok: bool
    attempts: int
    latency_ms: float
    error: str | None = None


class CircuitBreaker(_SharedBreaker):
    """The LLM's breaker: the shared Phase 3 breaker (single half-open probe, metrics) with the
    Phase 2 constructor signature."""

    def __init__(self, threshold: int = 5, cooldown_s: float = 30.0, name: str = "llm") -> None:
        super().__init__(name, threshold, cooldown_s)


@dataclass
class ResilientLLM:
    """Timeout budget + retries + circuit breaker around a provider."""

    provider: Any  # LLMProvider
    retries: int = 1
    backoff_s: float = 0.2
    breaker: CircuitBreaker = field(default_factory=CircuitBreaker)

    @property
    def name(self) -> str:
        return str(self.provider.name)

    @property
    def external(self) -> bool:
        return bool(self.provider.external)

    @property
    def configured(self) -> bool:
        return str(self.provider.name) != "null"

    def complete(
        self,
        prompt: str,
        *,
        system: str = "",
        max_tokens: int = 1024,
        timeout_s: float = 10.0,
        purpose: str = "",
        prompt_version: str = "",
    ) -> tuple[str, LLMCallRecord]:
        """Return (text, record). Raises ``LLMUnavailable`` when no answer was obtained
        within ``timeout_s`` (the budget covers every attempt)."""
        t0 = time.perf_counter()
        deadline = time.monotonic() + timeout_s
        attempts = 0
        last: str | None = None
        if not self.configured:  # NullLLMProvider: expected, not an incident; don't log
            raise LLMUnavailable("no LLM provider configured")
        if not self.breaker.allow():
            raise LLMUnavailable("circuit open")
        while attempts <= self.retries:
            remaining = deadline - time.monotonic()
            if remaining <= 0.01:
                last = last or "timeout"
                break
            attempts += 1
            try:
                text = self.provider.complete(
                    prompt, system=system, max_tokens=max_tokens, timeout_s=remaining
                )
            except LLMUnavailable as exc:  # not configured: retrying cannot help
                last = f"unavailable: {exc}"
                if self.configured:
                    self.breaker.failure()
                break
            except Exception as exc:
                last = type(exc).__name__
                self.breaker.failure()
                if attempts <= self.retries and self.breaker.allow():
                    time.sleep(min(self.backoff_s * attempts, max(0.0, remaining / 2)))
                    continue
                break
            self.breaker.success()
            elapsed = round((time.perf_counter() - t0) * 1000, 2)
            return text, LLMCallRecord(self.name, purpose, prompt_version, True, attempts, elapsed)
        log.warning(
            "llm_call_failed",
            provider=self.name,
            purpose=purpose,
            attempts=attempts,
            error=last,
            breaker=self.breaker.state,
        )
        raise LLMUnavailable(last or "failed")


__all__ = ["CircuitBreaker", "LLMCallRecord", "LLMError", "LLMUnavailable", "ResilientLLM"]
