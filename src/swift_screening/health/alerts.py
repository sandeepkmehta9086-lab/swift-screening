"""Operational alerts: what the self-healing, freshness, drift and governance code raises when
it detects a failure or takes a fallback.

Every alert is (1) counted in ``swift_screening_ops_alerts_total{kind,severity}`` for
Prometheus/Alertmanager, (2) logged as a structured ``ops_alert`` event, and (3) stored in the
``ops_events`` table when a database is configured (de-duplicated: the same kind+key within
``dedupe_s`` bumps a counter instead of adding a row). Alerts never contain payment data.
"""

from __future__ import annotations

import threading
from collections import deque
from datetime import UTC, datetime
from typing import Any

import structlog

from swift_screening.observability import metrics

log = structlog.get_logger("swift_screening.ops")

# Alert kinds (stable identifiers; dashboards and runbooks key on them).
BREAKER_OPEN = "BREAKER_OPEN"
INDEX_UNAVAILABLE = "INDEX_UNAVAILABLE"
SEMANTIC_UNAVAILABLE = "SEMANTIC_UNAVAILABLE"
SCORER_UNAVAILABLE = "SCORER_UNAVAILABLE"
DLQ_POISON_MESSAGE = "DLQ_POISON_MESSAGE"
LIST_SLA_BREACH = "LIST_SLA_BREACH"
LIST_REFRESH_FAILED = "LIST_REFRESH_FAILED"
LIST_SHRINK_REJECTED = "LIST_SHRINK_REJECTED"
LIST_CLOCK_SKEW = "LIST_CLOCK_SKEW"
CONFIG_RELOAD_FAILED = "CONFIG_RELOAD_FAILED"
CONFIG_APPROVAL_REQUIRED = "CONFIG_APPROVAL_REQUIRED"
DRIFT_ALERT_RATE = "DRIFT_ALERT_RATE"
DRIFT_SCORE_DISTRIBUTION = "DRIFT_SCORE_DISTRIBUTION"
DRIFT_HIT_MIX = "DRIFT_HIT_MIX"
MODEL_AUTO_ROLLBACK = "MODEL_AUTO_ROLLBACK"
BATCH_JOB_RESUMED = "BATCH_JOB_RESUMED"


class OpsAlerts:
    def __init__(self, db: Any = None, *, dedupe_s: float = 300.0, keep: int = 500) -> None:
        self.db = db
        self.dedupe_s = dedupe_s
        self._recent: deque[dict[str, Any]] = deque(maxlen=keep)
        self._lock = threading.Lock()

    def raise_alert(
        self,
        kind: str,
        message: str,
        *,
        key: str = "",
        severity: str = "warning",
        tenant_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = datetime.now(UTC)
        details = details or {}
        key = key or kind
        metrics.OPS_ALERTS.labels(kind, severity).inc()
        log.warning(
            "ops_alert", kind=kind, key=key, severity=severity, tenant=tenant_id, msg=message
        )
        event: dict[str, Any] = {
            "kind": kind,
            "severity": severity,
            "key": key,
            "tenant_id": tenant_id,
            "message": message,
            "details": details,
            "count": 1,
            "first_at": now.isoformat(),
            "last_at": now.isoformat(),
        }
        if self.db is not None:
            try:
                from swift_screening.storage.phase3 import Phase3Store

                event, _ = Phase3Store(self.db).upsert_event(
                    kind=kind,
                    severity=severity,
                    key=key,
                    message=message,
                    details=details,
                    tenant_id=tenant_id,
                    now=now,
                    dedupe_s=self.dedupe_s,
                )
            except Exception as exc:  # the DB may be the thing that is down: keep in memory
                log.error("ops_alert_store_failed", error_type=type(exc).__name__)
        with self._lock:
            self._recent.appendleft(event)
        return event

    def recent(
        self, *, tenant_id: str | None = None, kind: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        if self.db is not None:
            try:
                from swift_screening.storage.phase3 import Phase3Store

                return Phase3Store(self.db).events(tenant_id=tenant_id, kind=kind, limit=limit)
            except Exception:  # fall back to the in-memory ring
                log.warning("ops_alert_read_failed")
        with self._lock:
            out = [
                e
                for e in self._recent
                if (tenant_id is None or e.get("tenant_id") in {None, tenant_id})
                and (kind is None or e["kind"] == kind)
            ]
        return out[:limit]
