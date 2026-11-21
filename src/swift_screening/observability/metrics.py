from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

REGISTRY = CollectorRegistry()

SCREENINGS = Counter(
    "swift_screening_decisions_total",
    "Screening decisions",
    ["tenant", "decision", "format"],
    registry=REGISTRY,
)
REASONS = Counter(
    "swift_screening_reasons_total", "Reason codes emitted", ["reason"], registry=REGISTRY
)
LATENCY = Histogram(
    "swift_screening_latency_seconds",
    "End-to-end screening latency",
    ["format"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.15, 0.25, 0.5, 1, 2, 5),
    registry=REGISTRY,
)
LIST_AGE = Gauge(
    "swift_screening_list_age_hours",
    "Hours since last successful list refresh",
    ["list_id"],
    registry=REGISTRY,
)
LIST_ENTRIES = Gauge(
    "swift_screening_list_entries",
    "Entries in the current list snapshot",
    ["list_id"],
    registry=REGISTRY,
)

# ---------------------------------------------------------------------- Phase 3 (self-healing)
BREAKER_STATE = Gauge(
    "swift_screening_breaker_state",
    "Circuit breaker state (0 closed, 1 half-open, 2 open)",
    ["breaker"],
    registry=REGISTRY,
)
BREAKER_TRANSITIONS = Counter(
    "swift_screening_breaker_transitions_total",
    "Circuit breaker state transitions",
    ["breaker", "to_state"],
    registry=REGISTRY,
)
OPS_ALERTS = Counter(
    "swift_screening_ops_alerts_total",
    "Operational alerts raised (self-healing, freshness, drift, governance)",
    ["kind", "severity"],
    registry=REGISTRY,
)
DLQ_MESSAGES = Counter(
    "swift_screening_dlq_total",
    "Messages recorded in the dead-letter queue",
    ["tenant", "reason"],
    registry=REGISTRY,
)
FALLBACKS = Counter(
    "swift_screening_fallbacks_total",
    "Degraded-mode fallbacks taken (scorer->deterministic, semantic->fuzzy, index->REVIEW)",
    ["component"],
    registry=REGISTRY,
)
DRIFT_ALERT_RATE = Gauge(
    "swift_screening_drift_alert_rate_ratio",
    "Current/baseline alert-rate ratio per corridor (last drift run)",
    ["tenant", "segment"],
    registry=REGISTRY,
)
