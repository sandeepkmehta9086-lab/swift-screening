"""OPA/Rego PolicyEngine (Agent.md Phase 3, task 7), behind the same interface as the Python
engine (``interfaces.PolicyEngine``).

The decision rules live in ``decision/rego/policy.rego`` and are evaluated by an OPA server
(``SWIFT_SCREENING_OPA_URL``, e.g. a sidecar started with
``opa run --server src/swift_screening/decision/rego``). The Python side only prepares the
input: per-hit facts that need the name normaliser (``blockable``) are computed here, so the
policy itself is pure data -> decision.

Fail closed: if OPA cannot be reached, answers late, or answers something malformed, the
built-in Python engine decides and the outcome is raised to at least REVIEW with
``POLICY_ENGINE_UNAVAILABLE`` (never a PASS that OPA did not confirm).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import structlog

from swift_screening.config.models import TenantConfig
from swift_screening.decision.models import Decision
from swift_screening.decision.policy import PolicyContext, PolicyOutcome, _blockable_name
from swift_screening.decision.reason_codes import ReasonCode
from swift_screening.health.breaker import CircuitBreaker
from swift_screening.health.faults import FAULTS
from swift_screening.lists.model import WatchlistEntry
from swift_screening.matching.engine import RawHit
from swift_screening.matching.geo import GeoHit

log = structlog.get_logger("swift_screening.policy")
REGO_DIR = Path(__file__).with_name("rego")
REGO_POLICY = REGO_DIR / "policy.rego"
OPA_VERSION = "rules-rego-1.0"
DATA_PATH = "/v1/data/swift_screening/policy/result"


def policy_input(
    hits: list[RawHit],
    entries: list[WatchlistEntry],
    geo_hits: list[GeoHit],
    ctx: PolicyContext,
    tenant: TenantConfig,
) -> dict[str, Any]:
    """The JSON document the Rego policy decides on. Contains no names or message text."""
    return {
        "tenant": {
            "review": tenant.thresholds.review,
            "block": tenant.thresholds.block,
            "pep_action": tenant.pep_action,
            "internal_list_action": tenant.internal_list_action,
            "identifier_hit_action": tenant.identifier_hit_action,
            "stale_action": tenant.lists.stale_action,
        },
        "hits": [
            {
                "score": h.score,
                "list_type": entries[h.entry_idx].list_type.value,
                "exact_id": "exact_id" in h.methods,
                "truncated": "truncated" in h.methods,
                "blockable": _blockable_name(h, tenant),
            }
            for h in hits
        ],
        "geo": [{"kind": g.kind, "action": g.action} for g in geo_hits],
        "context": {
            "parse_errors": ctx.parse_errors,
            "missing_lists": list(ctx.missing_lists),
            "stale_lists": list(ctx.stale_lists),
            "forced_reasons": [r.value for r in ctx.forced_reasons],
            "possible_duplicate": ctx.possible_duplicate,
            "flags": [r.value for r in ctx.flags],
        },
    }


def outcome_from_opa(doc: Any, n_hits: int, n_geo: int) -> PolicyOutcome:
    """Validate OPA's answer strictly; anything unexpected raises ValueError (-> fail closed)."""
    if not isinstance(doc, dict):
        raise ValueError("OPA result missing")
    decision = Decision(doc["decision"])
    reasons = [ReasonCode(r) for r in doc["reasons"]]
    hit_actions = [Decision(a) for a in doc["hit_actions"]]
    geo_actions = [Decision(a) for a in doc["geo_actions"]]
    if len(hit_actions) != n_hits or len(geo_actions) != n_geo:
        raise ValueError("OPA result does not cover every hit / geo finding")
    if decision != Decision.PASS and not reasons:
        raise ValueError("non-PASS decision without a reason code")
    if decision == Decision.PASS and ReasonCode.NO_MATCH not in reasons:
        raise ValueError("PASS without NO_MATCH")
    return PolicyOutcome(decision, reasons, hit_actions, geo_actions)


def fail_closed(outcome: PolicyOutcome) -> PolicyOutcome:
    reasons: list[ReasonCode] = [r for r in outcome.reasons if r != ReasonCode.NO_MATCH]
    if ReasonCode.POLICY_ENGINE_UNAVAILABLE not in reasons:
        reasons.append(ReasonCode.POLICY_ENGINE_UNAVAILABLE)
    return PolicyOutcome(
        Decision.worst(outcome.decision, Decision.REVIEW),
        reasons,
        outcome.hit_actions,
        outcome.geo_actions,
    )


class OpaPolicyEngine:
    version = OPA_VERSION

    def __init__(
        self,
        url: str,
        fallback: Any,
        *,
        timeout_s: float = 0.5,
        transport: httpx.BaseTransport | None = None,
        breaker: CircuitBreaker | None = None,
    ) -> None:
        self.url = url.rstrip("/") + DATA_PATH
        self.fallback = fallback  # the Python engine
        self.timeout_s = timeout_s
        self._client = httpx.Client(timeout=timeout_s, transport=transport)
        self.breaker = breaker or CircuitBreaker("opa", threshold=3, cooldown_s=15.0)

    def query(self, doc: dict[str, Any]) -> Any:
        FAULTS.check("opa")
        r = self._client.post(self.url, json={"input": doc})
        r.raise_for_status()
        return r.json().get("result")

    def evaluate(
        self,
        hits: list[RawHit],
        entries: list[WatchlistEntry],
        geo_hits: list[GeoHit],
        ctx: Any,
        tenant: TenantConfig,
    ) -> PolicyOutcome:
        if self.breaker.allow():
            try:
                doc = self.query(policy_input(hits, entries, geo_hits, ctx, tenant))
                out = outcome_from_opa(doc, len(hits), len(geo_hits))
                self.breaker.success()
                return out
            except Exception as exc:
                self.breaker.failure()
                log.error("opa_unavailable", error_type=type(exc).__name__)
        return fail_closed(self.fallback.evaluate(hits, entries, geo_hits, ctx, tenant))

    def close(self) -> None:
        self._client.close()


class UnavailablePolicyEngine:
    """Stands in for a configured engine that was not set up (e.g. ``policy.engine: opa`` but
    no OPA URL): every outcome is the Python one, held for review at least."""

    def __init__(self, fallback: Any, name: str) -> None:
        self.fallback = fallback
        self.version = f"unavailable-{name}"

    def evaluate(
        self,
        hits: list[RawHit],
        entries: list[WatchlistEntry],
        geo_hits: list[GeoHit],
        ctx: Any,
        tenant: TenantConfig,
    ) -> PolicyOutcome:
        return fail_closed(self.fallback.evaluate(hits, entries, geo_hits, ctx, tenant))
