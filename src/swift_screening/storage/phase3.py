"""Phase 3 persistence: ops events, dead-letter queue, governance proposals, signed config
versions and resumable batch payloads.

Only *new* tables are added (``create_all`` creates them on start-up); no existing table changes,
so a Phase 1/2 database keeps working. Every governance-relevant state change also writes a row
to the hash-chained audit log in the same transaction.

Message bodies: the DLQ and resumable batch payloads are the only places that hold a raw body,
and only while needed - a DLQ body is dropped as soon as the message is resolved (or at its
retention expiry), a batch payload as soon as its item is screened. Stateless tenants never store
a body (I.3).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import DateTime, Integer, String, Text, UniqueConstraint, delete, select
from sqlalchemy.orm import Mapped, mapped_column

from swift_screening.storage.db import AuditRow, Base, Database, row_dict


def _utc(v: datetime | None) -> datetime | None:
    if v is None:
        return None
    return v if v.tzinfo else v.replace(tzinfo=UTC)


class OpsEventRow(Base):
    __tablename__ = "ops_events"

    event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(64), index=True)
    severity: Mapped[str] = mapped_column(String(16))
    key: Mapped[str] = mapped_column(String(256), index=True)
    tenant_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    message: Mapped[str] = mapped_column(Text)
    details_json: Mapped[str] = mapped_column(Text, default="{}")
    count: Mapped[int] = mapped_column(Integer, default=1)
    first_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class DlqRow(Base):
    __tablename__ = "dlq_messages"
    __table_args__ = (UniqueConstraint("tenant_id", "fmt", "input_hash", name="uq_dlq_msg"),)

    dlq_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    fmt: Mapped[str] = mapped_column(String(16))
    input_hash: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str] = mapped_column(String(64))
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    body: Mapped[str | None] = mapped_column(Text, nullable=True)  # dropped once resolved
    attempts: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(16), index=True)  # open|resolved|discarded
    alerted: Mapped[int] = mapped_column(Integer, default=0)
    last_screening_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    replays: Mapped[int] = mapped_column(Integer, default=0)
    first_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolution: Mapped[str | None] = mapped_column(Text, nullable=True)


class ProposalRow(Base):
    __tablename__ = "governance_proposals"

    proposal_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(32))  # config_patch | parser_patch | model | prompt
    source: Mapped[str] = mapped_column(String(32))  # rule_mining | parser_agent | manual
    fingerprint: Mapped[str] = mapped_column(String(64), index=True)
    title: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), index=True)
    sensitivity: Mapped[str] = mapped_column(String(16))  # lowering | raising | neutral
    labels_json: Mapped[str] = mapped_column(Text, default="[]")
    patch_json: Mapped[str] = mapped_column(Text, default="{}")
    diff_text: Mapped[str] = mapped_column(Text, default="")
    evidence_json: Mapped[str] = mapped_column(Text, default="{}")
    effect_json: Mapped[str] = mapped_column(Text, default="{}")
    approvals_json: Mapped[str] = mapped_column(Text, default="[]")
    created_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    applied_config_version: Mapped[str | None] = mapped_column(String(64), nullable=True)


class ConfigVersionRow(Base):
    __tablename__ = "config_versions"
    __table_args__ = (UniqueConstraint("tenant_id", "config_version", name="uq_cfg_ver"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    config_version: Mapped[str] = mapped_column(String(64))
    previous_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    config_json: Mapped[str] = mapped_column(Text)
    signature: Mapped[str] = mapped_column(String(128))
    key_id: Mapped[str] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class BatchPayloadRow(Base):
    """Unscreened batch items, so a job survives a worker crash (L.5). Deleted per item."""

    __tablename__ = "batch_payloads"
    __table_args__ = (UniqueConstraint("job_id", "item_index", name="uq_payload_item"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(String(64), index=True)
    item_index: Mapped[int] = mapped_column(Integer)
    payload_json: Mapped[str] = mapped_column(Text)


class BatchJobMetaRow(Base):
    __tablename__ = "batch_job_meta"

    job_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    list_versions_json: Mapped[str] = mapped_column(Text)
    webhook_url: Mapped[str | None] = mapped_column(Text, nullable=True)


def _decode(d: dict[str, Any]) -> dict[str, Any]:
    out = dict(d)
    for k in list(out):
        if k.endswith("_json"):
            out[k.removesuffix("_json")] = json.loads(out.pop(k) or "null")
        elif isinstance(out[k], datetime):
            out[k] = _utc(out[k]).isoformat()  # type: ignore[union-attr]
    return out


class Phase3Store:
    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------------ ops events
    def upsert_event(
        self,
        *,
        kind: str,
        severity: str,
        key: str,
        message: str,
        details: dict[str, Any],
        tenant_id: str | None,
        now: datetime,
        dedupe_s: float,
    ) -> tuple[dict[str, Any], bool]:
        """Insert, or bump the count of the same open event seen within ``dedupe_s``.
        Returns (event, created)."""
        with self.db._lock, self.db.session() as s:
            row = s.scalar(
                select(OpsEventRow)
                .where(OpsEventRow.kind == kind, OpsEventRow.key == key)
                .order_by(OpsEventRow.last_at.desc())
                .limit(1)
            )
            if row is not None and now - _utc(row.last_at) <= timedelta(seconds=dedupe_s):  # type: ignore[operator]
                row.count += 1
                row.last_at = now
                row.message = message
                row.details_json = json.dumps(details, sort_keys=True, default=str)
                return _decode(row_dict(row)), False
            row = OpsEventRow(
                event_id=f"evt_{uuid.uuid4().hex[:20]}",
                kind=kind,
                severity=severity,
                key=key,
                tenant_id=tenant_id,
                message=message,
                details_json=json.dumps(details, sort_keys=True, default=str),
                count=1,
                first_at=now,
                last_at=now,
            )
            s.add(row)
            s.flush()
            return _decode(row_dict(row)), True

    def events(
        self, *, tenant_id: str | None = None, kind: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        with self.db.session() as s:
            q = select(OpsEventRow)
            if tenant_id is not None:
                q = q.where(
                    (OpsEventRow.tenant_id == tenant_id) | (OpsEventRow.tenant_id.is_(None))
                )
            if kind:
                q = q.where(OpsEventRow.kind == kind)
            q = q.order_by(OpsEventRow.last_at.desc()).limit(limit)
            return [_decode(row_dict(r)) for r in s.scalars(q)]

    # ------------------------------------------------------------------ DLQ
    def dlq_record(
        self,
        *,
        tenant_id: str,
        fmt: str,
        input_hash: str,
        reason: str,
        error: str | None,
        body: str | None,
        screening_id: str,
        now: datetime,
    ) -> dict[str, Any]:
        with self.db._lock, self.db.session() as s:
            row = s.scalar(
                select(DlqRow).where(
                    DlqRow.tenant_id == tenant_id,
                    DlqRow.fmt == fmt,
                    DlqRow.input_hash == input_hash,
                )
            )
            if row is None:
                row = DlqRow(
                    dlq_id=f"dlq_{uuid.uuid4().hex[:20]}",
                    tenant_id=tenant_id,
                    fmt=fmt,
                    input_hash=input_hash,
                    reason=reason,
                    error=error,
                    body=body,
                    attempts=1,
                    status="open",
                    alerted=0,
                    last_screening_id=screening_id,
                    replays=0,
                    first_at=now,
                    last_at=now,
                )
                # No extra audit row: the screening that failed is already audited (one row per
                # screening stays true); DLQ *actions* (replays) are audited.
                s.add(row)
            else:
                row.attempts += 1
                row.last_at = now
                row.reason = reason
                row.error = error
                row.last_screening_id = screening_id
                if row.status != "open":  # failing again after a resolution: reopen
                    row.status = "open"
                    row.resolved_at = None
                if row.body is None and body is not None:
                    row.body = body
            return row_dict(row)

    def dlq_mark_alerted(self, dlq_id: str) -> None:
        with self.db.session() as s:
            row = s.get(DlqRow, dlq_id)
            if row is not None:
                row.alerted = 1

    def dlq_list(
        self, tenant_id: str, *, status: str | None = "open", limit: int = 100
    ) -> list[dict[str, Any]]:
        with self.db.session() as s:
            q = select(DlqRow).where(DlqRow.tenant_id == tenant_id)
            if status:
                q = q.where(DlqRow.status == status)
            q = q.order_by(DlqRow.last_at.desc()).limit(limit)
            return [_public_dlq(row_dict(r)) for r in s.scalars(q)]

    def dlq_get(self, tenant_id: str | None, dlq_id: str) -> dict[str, Any] | None:
        with self.db.session() as s:
            row = s.get(DlqRow, dlq_id)
            if row is None or (tenant_id is not None and row.tenant_id != tenant_id):
                return None
            return row_dict(row)

    def dlq_open_ids(self, tenant_id: str | None = None) -> list[str]:
        with self.db.session() as s:
            q = select(DlqRow.dlq_id).where(DlqRow.status == "open")
            if tenant_id:
                q = q.where(DlqRow.tenant_id == tenant_id)
            return list(s.scalars(q))

    def dlq_after_replay(
        self, dlq_id: str, *, resolved: bool, screening_id: str, outcome: str, now: datetime
    ) -> dict[str, Any] | None:
        with self.db._lock, self.db.session() as s:
            row = s.get(DlqRow, dlq_id)
            if row is None:
                return None
            row.replays += 1
            row.last_screening_id = screening_id
            row.last_at = now
            if resolved:
                row.status = "resolved"
                row.resolved_at = now
                row.resolution = outcome
                row.body = None  # no longer needed: drop the payment data
            s.flush()
            self.db._append_audit(
                s,
                row.tenant_id,
                "dlq_replayed",
                dlq_id,
                {"screening_id": screening_id, "resolved": resolved, "outcome": outcome},
                now,
            )
            return _public_dlq(row_dict(row))

    def dlq_purge(self, retention_days: int, now: datetime) -> int:
        cutoff = now - timedelta(days=retention_days)
        n = 0
        with self.db.session() as s:
            for row in s.scalars(select(DlqRow).where(DlqRow.body.is_not(None))):
                if _utc(row.last_at) < cutoff:  # type: ignore[operator]
                    row.body = None
                    if row.status == "open":
                        row.status = "discarded"
                        row.resolution = "retention expired"
                    n += 1
        return n

    # ------------------------------------------------------------------ proposals
    def add_proposal(self, row: dict[str, Any], audit_payload: dict[str, Any]) -> dict[str, Any]:
        now = row["created_at"]
        with self.db._lock, self.db.session() as s:
            obj = ProposalRow(**row)
            s.add(obj)
            s.flush()
            self.db._append_audit(
                s, row["tenant_id"], "proposal_created", row["proposal_id"], audit_payload, now
            )
            return _decode(row_dict(obj))

    def find_open_proposal(self, tenant_id: str, fingerprint: str) -> dict[str, Any] | None:
        with self.db.session() as s:
            row = s.scalar(
                select(ProposalRow).where(
                    ProposalRow.tenant_id == tenant_id,
                    ProposalRow.fingerprint == fingerprint,
                    ProposalRow.status.in_(["pending", "approved"]),
                )
            )
            return _decode(row_dict(row)) if row else None

    def proposals(
        self, tenant_id: str, *, status: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        with self.db.session() as s:
            q = select(ProposalRow).where(ProposalRow.tenant_id == tenant_id)
            if status:
                q = q.where(ProposalRow.status == status)
            q = q.order_by(ProposalRow.created_at.desc()).limit(limit)
            return [_decode(row_dict(r)) for r in s.scalars(q)]

    def get_proposal(self, tenant_id: str, proposal_id: str) -> dict[str, Any] | None:
        with self.db.session() as s:
            row = s.get(ProposalRow, proposal_id)
            if row is None or row.tenant_id != tenant_id:
                return None
            return _decode(row_dict(row))

    def update_proposal(
        self,
        tenant_id: str,
        proposal_id: str,
        *,
        expect_status: set[str],
        changes: dict[str, Any],
        audit_event: str,
        audit_payload: dict[str, Any],
        now: datetime,
    ) -> dict[str, Any] | None:
        with self.db._lock, self.db.session() as s:
            row = s.get(ProposalRow, proposal_id)
            if row is None or row.tenant_id != tenant_id or row.status not in expect_status:
                return None
            for k, v in changes.items():
                setattr(row, k, v)
            row.updated_at = now
            s.flush()
            self.db._append_audit(s, tenant_id, audit_event, proposal_id, audit_payload, now)
            return _decode(row_dict(row))

    def audit_events(
        self, *, tenant_id: str | None, event_type: str, ref_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Audit rows of one type (payload decoded); used to prove approvals exist."""
        with self.db.session() as s:
            q = select(AuditRow).where(AuditRow.event_type == event_type)
            if tenant_id is not None:
                q = q.where(AuditRow.tenant_id == tenant_id)
            if ref_id is not None:
                q = q.where(AuditRow.ref_id == ref_id)
            out = []
            for r in s.scalars(q.order_by(AuditRow.seq)):
                body = json.loads(r.payload_json)
                out.append({"seq": r.seq, "ref_id": r.ref_id, **body})
            return out

    # ------------------------------------------------------------------ config versions
    def record_config_version(self, row: dict[str, Any], audit_payload: dict[str, Any]) -> bool:
        """Insert a signed config version. False if this version is already recorded."""
        from sqlalchemy.exc import IntegrityError

        with self.db._lock:
            try:
                with self.db.session() as s:
                    s.add(ConfigVersionRow(**row))
                    s.flush()
                    self.db._append_audit(
                        s,
                        row["tenant_id"],
                        "config_version",
                        row["config_version"],
                        audit_payload,
                        row["created_at"],
                    )
                return True
            except IntegrityError:
                return False

    def config_versions(self, tenant_id: str | None = None) -> list[dict[str, Any]]:
        with self.db.session() as s:
            q = select(ConfigVersionRow)
            if tenant_id:
                q = q.where(ConfigVersionRow.tenant_id == tenant_id)
            return [row_dict(r) for r in s.scalars(q.order_by(ConfigVersionRow.id))]

    # ------------------------------------------------------------------ batch payloads
    def save_payloads(
        self,
        job_id: str,
        items: list[dict[str, Any]],
        list_versions: dict[str, str],
        webhook: str | None,
    ) -> None:
        with self.db.session() as s:
            s.add(
                BatchJobMetaRow(
                    job_id=job_id,
                    list_versions_json=json.dumps(list_versions, sort_keys=True),
                    webhook_url=webhook,
                )
            )
            for i, it in enumerate(items):
                s.add(BatchPayloadRow(job_id=job_id, item_index=i, payload_json=json.dumps(it)))

    def pending_payloads(self, job_id: str) -> list[tuple[int, dict[str, Any]]]:
        with self.db.session() as s:
            q = (
                select(BatchPayloadRow)
                .where(BatchPayloadRow.job_id == job_id)
                .order_by(BatchPayloadRow.item_index)
            )
            return [(r.item_index, json.loads(r.payload_json)) for r in s.scalars(q)]

    def job_meta(self, job_id: str) -> dict[str, Any] | None:
        with self.db.session() as s:
            row = s.get(BatchJobMetaRow, job_id)
            if row is None:
                return None
            return {
                "list_versions": json.loads(row.list_versions_json),
                "webhook_url": row.webhook_url,
            }

    def drop_payload(self, job_id: str, item_index: int) -> None:
        with self.db.session() as s:
            s.execute(
                delete(BatchPayloadRow).where(
                    BatchPayloadRow.job_id == job_id, BatchPayloadRow.item_index == item_index
                )
            )

    def drop_job_payloads(self, job_id: str) -> None:
        with self.db.session() as s:
            s.execute(delete(BatchPayloadRow).where(BatchPayloadRow.job_id == job_id))

    def done_item_indexes(self, job_id: str) -> set[int]:
        from swift_screening.storage.db import BatchItemRow

        with self.db.session() as s:
            q = select(BatchItemRow.item_index).where(BatchItemRow.job_id == job_id)
            return set(s.scalars(q))


def _public_dlq(d: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in d.items() if k != "body"}
    out["has_body"] = d.get("body") is not None
    for k, v in list(out.items()):
        if isinstance(v, datetime):
            out[k] = _utc(v).isoformat()  # type: ignore[union-attr]
    out["alerted"] = bool(out.get("alerted"))
    return out
