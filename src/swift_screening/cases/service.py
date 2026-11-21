"""Alert workflow, four-eyes approval, SLA escalation and analyst feedback.

States::

    open ──true_match────────────────────────────────▶ closed_true_match
      │  ──false_positive (low score, not BLOCK)─────▶ closed_false_positive
      │  ──false_positive (BLOCK or high score)──▶ pending_approval
      │  ──needs_info──▶ needs_info (back to open on the next disposition)
    pending_approval ──approve (different analyst)──▶ closed_false_positive
                     ──reject  (different analyst)──▶ open

Rules enforced here, not in the UI:
* every disposition needs a reason and an analyst ID (J.2);
* releasing a BLOCK, or calling a high-score hit a false positive, needs a second analyst (J.3);
* the second analyst can never be the first one (J.4);
* closing a case writes labelled pairs to the feedback table (J.5);
* an alert past its SLA and not closed is flagged ``sla_breached`` (J.6).

Analyst IDs are asserted by the calling system (Phase 2 has API-key auth per tenant, not per
user); four-eyes compares those IDs. Bind them to real identities (SSO) before production use.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal

from swift_screening.config.models import TenantConfig
from swift_screening.decision.models import Decision, ScreeningResult
from swift_screening.storage.db import Database, Phase2Store

Disposition = Literal["true_match", "false_positive", "needs_info"]
OPEN_STATES = {"open", "needs_info"}
CLOSED_STATES = {"closed_true_match", "closed_false_positive"}
ALL_STATES = OPEN_STATES | CLOSED_STATES | {"pending_approval"}


class CaseError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def highlight_spans(value: str | None, matched: str) -> list[list[int]]:
    """Character spans in the input value of words that also occur in the matched list name
    (case-insensitive, ASCII-folded by the caller's eye; used for the side-by-side view)."""
    if not value:
        return []
    words = {w.lower() for w in re.findall(r"[^\W_]{2,}", matched)}
    return [
        [m.start(), m.end()]
        for m in re.finditer(r"[^\W_]{2,}", value)
        if m.group(0).lower() in words
    ]


class CaseService:
    def __init__(
        self,
        db: Database,
        load_result: Callable[[TenantConfig, str], ScreeningResult | None],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.store = Phase2Store(db)
        self.load_result = load_result
        self.clock = clock

    # ------------------------------------------------------------------ queries
    def _view(self, alert: dict[str, Any]) -> dict[str, Any]:
        out = dict(alert)
        for k in ("created_at", "updated_at", "sla_due_at", "closed_at"):
            if out.get(k) is not None:
                out[k] = _aware(out[k]).isoformat()
        out["sla_breached"] = alert["status"] not in CLOSED_STATES and self.clock() > _aware(
            alert["sla_due_at"]
        )
        out["four_eyes_required"] = alert["status"] == "pending_approval"
        return out

    def list_alerts(
        self,
        tenant: TenantConfig,
        *,
        status: str | None = None,
        decision: str | None = None,
        sla_breached: bool | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        statuses: list[str] | None
        if status in {None, "", "all"}:
            statuses = None
        elif status == "active":
            statuses = sorted(OPEN_STATES | {"pending_approval"})
        else:
            if status not in ALL_STATES:
                raise CaseError(422, f"unknown status {status!r}")
            statuses = [str(status)]
        rows = self.store.list_alerts(
            tenant.tenant_id, statuses=statuses, decision=decision, limit=limit, offset=offset
        )
        views = [self._view(r) for r in rows]
        if sla_breached is not None:
            views = [v for v in views if v["sla_breached"] == sla_breached]
        return views

    def get_alert(self, tenant: TenantConfig, alert_id: str) -> dict[str, Any]:
        alert = self.store.get_alert(tenant.tenant_id, alert_id)
        if alert is None:
            raise CaseError(404, "not found")
        view = self._view(alert)
        result = self.load_result(tenant, alert["screening_id"])
        view["result"] = result.model_dump(mode="json") if result else None
        view["evidence"] = [
            {
                "hit_id": h.hit_id,
                "field": h.field,
                "role": h.role,
                "input_value": h.input_value,
                "input_highlights": highlight_spans(h.input_value, h.matched_entry.matched_name),
                "list": h.matched_entry.list,
                "entry_id": h.matched_entry.id,
                "entry_name": h.matched_entry.name,
                "matched_name": h.matched_entry.matched_name,
                "score": h.score,
                "shadow_score": h.shadow_score,
                "action": h.action,
                "explanation": h.explanation,
            }
            for h in (result.hits if result else [])
        ]
        return view

    # ------------------------------------------------------------------ actions
    def dispose(
        self,
        tenant: TenantConfig,
        alert_id: str,
        *,
        disposition: Disposition,
        reason: str,
        analyst_id: str,
    ) -> dict[str, Any]:
        alert = self.store.get_alert(tenant.tenant_id, alert_id)
        if alert is None:
            raise CaseError(404, "not found")
        if alert["status"] not in OPEN_STATES:
            raise CaseError(409, f"alert is {alert['status']}; disposition not allowed")
        now = self.clock()
        changes: dict[str, Any] = {
            "disposition": disposition,
            "reason": reason,
            "analyst_id": analyst_id,
            "approver_id": None,
            "approver_reason": None,
        }
        feedback: list[dict[str, Any]] = []
        if disposition == "needs_info":
            changes["status"] = "needs_info"
        elif disposition == "true_match":
            changes |= {"status": "closed_true_match", "closed_at": now}
            feedback = self._labelled_pairs(tenant, alert, "true_match", reason, analyst_id)
        else:
            high = (alert["max_score"] or 0.0) >= tenant.four_eyes_min_score
            if alert["decision"] == Decision.BLOCK.value or high:  # J.3
                changes["status"] = "pending_approval"
            else:
                changes |= {"status": "closed_false_positive", "closed_at": now}
                feedback = self._labelled_pairs(tenant, alert, "false_positive", reason, analyst_id)
        updated = self.store.transition_alert(
            tenant.tenant_id,
            alert_id,
            expect_status=OPEN_STATES,
            changes=changes,
            audit_event="disposition",
            audit_payload={
                "alert_id": alert_id,
                "screening_id": alert["screening_id"],
                "disposition": disposition,
                "analyst_id": analyst_id,
                "status": changes["status"],
                "reason_sha256": _digest(reason),
            },
            feedback=feedback,
        )
        if updated is None:
            raise CaseError(409, "alert changed concurrently; reload and retry")
        return self._view(updated)

    def approve(
        self,
        tenant: TenantConfig,
        alert_id: str,
        *,
        approve: bool,
        reason: str,
        analyst_id: str,
    ) -> dict[str, Any]:
        alert = self.store.get_alert(tenant.tenant_id, alert_id)
        if alert is None:
            raise CaseError(404, "not found")
        if alert["status"] != "pending_approval":
            raise CaseError(409, f"alert is {alert['status']}; nothing to approve")
        if analyst_id.strip().lower() == (alert["analyst_id"] or "").strip().lower():  # J.4
            raise CaseError(409, "four-eyes: the approver must be a different analyst")
        changes: dict[str, Any] = {"approver_id": analyst_id, "approver_reason": reason}
        feedback: list[dict[str, Any]] = []
        if approve:
            changes |= {"status": "closed_false_positive", "closed_at": self.clock()}
            feedback = self._labelled_pairs(
                tenant, alert, "false_positive", alert["reason"] or reason, alert["analyst_id"]
            )
        else:
            changes |= {"status": "open", "disposition": None}
        updated = self.store.transition_alert(
            tenant.tenant_id,
            alert_id,
            expect_status={"pending_approval"},
            changes=changes,
            audit_event="four_eyes_approval" if approve else "four_eyes_rejection",
            audit_payload={
                "alert_id": alert_id,
                "screening_id": alert["screening_id"],
                "first_analyst_id": alert["analyst_id"],
                "approver_id": analyst_id,
                "approved": approve,
                "reason_sha256": _digest(reason),
            },
            feedback=feedback,
        )
        if updated is None:
            raise CaseError(409, "alert changed concurrently; reload and retry")
        return self._view(updated)

    # ------------------------------------------------------------------ feedback
    def feedback(
        self,
        tenant: TenantConfig,
        screening_id: str,
        *,
        label: Literal["true_match", "false_positive"],
        reason: str,
        analyst_id: str,
        hit_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        result = self.load_result(tenant, screening_id)
        if result is None:
            raise CaseError(404, "not found")
        known = {h.hit_id for h in result.hits}
        if hit_ids:
            unknown = sorted(set(hit_ids) - known)
            if unknown:
                raise CaseError(422, f"unknown hit_id(s): {', '.join(unknown)}")
        if not result.hits:
            raise CaseError(422, "result has no watchlist hits to label")
        rows = self._pairs(tenant, result, label, reason, analyst_id, hit_ids, "feedback_api")
        self.store.add_feedback(
            rows,
            {
                "screening_id": screening_id,
                "label": label,
                "analyst_id": analyst_id,
                "hits": [r["hit_id"] for r in rows],
                "reason_sha256": _digest(reason),
            },
        )
        return [self._feedback_view(r) for r in rows]

    def list_feedback(self, tenant: TenantConfig, *, limit: int = 100) -> list[dict[str, Any]]:
        return [
            self._feedback_view(r) for r in self.store.list_feedback(tenant.tenant_id, limit=limit)
        ]

    @staticmethod
    def _feedback_view(row: dict[str, Any]) -> dict[str, Any]:
        out = {k: v for k, v in row.items() if k != "pair_json"}
        out["pair"] = json.loads(row["pair_json"])
        if out.get("created_at") is not None:
            out["created_at"] = _aware(out["created_at"]).isoformat()
        return out

    def _labelled_pairs(
        self,
        tenant: TenantConfig,
        alert: dict[str, Any],
        label: str,
        reason: str,
        analyst_id: str | None,
    ) -> list[dict[str, Any]]:
        result = self.load_result(tenant, alert["screening_id"])
        if result is None or not result.hits:
            return []
        return self._pairs(tenant, result, label, reason, analyst_id or "", None, "disposition")

    def _pairs(
        self,
        tenant: TenantConfig,
        result: ScreeningResult,
        label: str,
        reason: str,
        analyst_id: str,
        hit_ids: list[str] | None,
        source: str,
    ) -> list[dict[str, Any]]:
        now = self.clock()
        stateless = tenant.stateless or tenant.public_mode or result.stateless
        rows = []
        for h in result.hits:
            if hit_ids and h.hit_id not in hit_ids:
                continue
            pair = {
                "input_value": None if stateless else h.input_value,
                "field": h.field,
                "role": h.role,
                "list": h.matched_entry.list,
                "entry_id": h.matched_entry.id,
                "matched_name": h.matched_entry.matched_name,
                "matched_name_kind": h.matched_entry.matched_name_kind,
                "list_version": result.list_versions.get(h.matched_entry.list),
                "score": h.score,
                "shadow_score": h.shadow_score,
                "match_type": h.match_type,
                "candidate_sources": h.candidate_sources,
            }
            rows.append(
                {
                    "feedback_id": f"fb_{uuid.uuid4().hex[:24]}",
                    "tenant_id": tenant.tenant_id,
                    "screening_id": result.screening_id,
                    "hit_id": h.hit_id,
                    "label": label,
                    "reason": reason,
                    "analyst_id": analyst_id,
                    "source": source,
                    "pair_json": json.dumps(pair, sort_keys=True),
                    "created_at": now,
                }
            )
        return rows


def _digest(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode()).hexdigest()
