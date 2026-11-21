"""Persistence: screening results + hash-chained append-only audit log (SQLAlchemy 2.x).

Works on PostgreSQL (production) and SQLite (tests / local demo). Raw message bodies are never
stored. In stateless mode the stored result is redacted (no input values) as well.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import (
    DateTime,
    Float,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    select,
    text,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

GENESIS_HASH = "0" * 64


class Base(DeclarativeBase):
    pass


class ResultRow(Base):
    __tablename__ = "screening_results"
    __table_args__ = (UniqueConstraint("tenant_id", "idempotency_key", name="uq_tenant_idem"),)

    screening_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(64))
    input_hash: Mapped[str] = mapped_column(String(64), index=True)
    decision: Mapped[str] = mapped_column(String(16))
    result_json: Mapped[str] = mapped_column(Text)
    redacted: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class AuditRow(Base):
    __tablename__ = "audit_log"

    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    event_type: Mapped[str] = mapped_column(String(32))
    ref_id: Mapped[str | None] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    payload_json: Mapped[str] = mapped_column(Text)
    prev_hash: Mapped[str] = mapped_column(String(64))
    row_hash: Mapped[str] = mapped_column(String(64), unique=True)


class AlertRow(Base):
    """Phase 2 case management: one alert per REVIEW/BLOCK screening."""

    __tablename__ = "alerts"

    alert_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    screening_id: Mapped[str] = mapped_column(String(64), unique=True)
    decision: Mapped[str] = mapped_column(String(16))
    max_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    hit_count: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(32), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    sla_due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    disposition: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    analyst_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    approver_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    approver_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class FeedbackRow(Base):
    """Labelled (input, list entry) pairs from analysts: training data for the scorer."""

    __tablename__ = "feedback"

    feedback_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    screening_id: Mapped[str] = mapped_column(String(64), index=True)
    hit_id: Mapped[str] = mapped_column(String(32))
    label: Mapped[str] = mapped_column(String(32))
    reason: Mapped[str] = mapped_column(Text)
    analyst_id: Mapped[str] = mapped_column(String(128))
    source: Mapped[str] = mapped_column(String(32))  # feedback_api | disposition
    pair_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class BatchJobRow(Base):
    __tablename__ = "batch_jobs"

    job_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    state: Mapped[str] = mapped_column(String(16))  # queued|running|completed|failed
    total: Mapped[int] = mapped_column(Integer)
    processed: Mapped[int] = mapped_column(Integer, default=0)
    webhook_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    webhook_state: Mapped[str | None] = mapped_column(String(16), nullable=True)
    webhook_attempts: Mapped[int] = mapped_column(Integer, default=0)
    webhook_last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class BatchItemRow(Base):
    __tablename__ = "batch_items"
    __table_args__ = (UniqueConstraint("job_id", "item_index", name="uq_job_item"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(String(64), index=True)
    item_index: Mapped[int] = mapped_column(Integer)
    ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    screening_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decision: Mapped[str] = mapped_column(String(16))
    reason_codes: Mapped[str] = mapped_column(Text)  # JSON list
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


def row_dict(row: Any) -> dict[str, Any]:
    return {c.name: getattr(row, c.name) for c in row.__table__.columns}


class AuditHead(Base):
    __tablename__ = "audit_head"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    last_hash: Mapped[str] = mapped_column(String(64))
    last_seq: Mapped[int] = mapped_column(Integer)


def canonical_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def chain_hash(prev_hash: str, payload_json: str) -> str:
    return hashlib.sha256(f"{prev_hash}|{payload_json}".encode()).hexdigest()


class StorageUnavailable(Exception):
    """The database cannot be reached; the API must answer 503, never PASS."""


class Database:
    def __init__(self, url: str) -> None:
        kwargs: dict[str, Any] = {"future": True, "pool_pre_ping": True}
        if url.startswith("sqlite"):
            kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
        self.engine: Engine = create_engine(url, **kwargs)
        if url.startswith("sqlite"):

            @event.listens_for(self.engine, "connect")
            def _pragmas(dbapi_conn: Any, _: Any) -> None:
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA busy_timeout=30000")
                cur.close()

        self.is_postgres = self.engine.dialect.name == "postgresql"
        self.Session = sessionmaker(self.engine, expire_on_commit=False)
        self._lock = threading.Lock()

    def create_all(self) -> None:
        from swift_screening.storage import phase3  # noqa: F401  (registers Phase 3 tables)

        Base.metadata.create_all(self.engine)

    def ping(self) -> bool:
        from swift_screening.health.faults import FAULTS

        try:
            FAULTS.check("db")
            with self.engine.connect() as c:
                c.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    @contextmanager
    def session(self) -> Iterator[Session]:
        from swift_screening.health.faults import FAULTS

        FAULTS.check("db")  # chaos tests: inject StorageUnavailable here (no-op in production)
        try:
            with self.Session.begin() as s:
                yield s
        except Exception as exc:
            from sqlalchemy.exc import OperationalError

            if isinstance(exc, OperationalError):
                raise StorageUnavailable(str(exc)) from exc
            raise

    # ------------------------------------------------------------------ results
    def find_by_idempotency(self, tenant_id: str, key: str) -> str | None:
        with self.session() as s:
            row = s.scalar(
                select(ResultRow).where(
                    ResultRow.tenant_id == tenant_id, ResultRow.idempotency_key == key
                )
            )
            return row.result_json if row else None

    def get_result(self, tenant_id: str, screening_id: str) -> str | None:
        with self.session() as s:
            row = s.get(ResultRow, screening_id)
            if row is None or row.tenant_id != tenant_id:
                return None  # never reveal another tenant's result exists
            return row.result_json

    def save_result_with_audit(
        self,
        *,
        screening_id: str,
        tenant_id: str,
        idempotency_key: str,
        input_hash: str,
        decision: str,
        result_json: str,
        redacted: bool,
        audit_payload: dict[str, Any],
        created_at: datetime,
        alert: dict[str, Any] | None = None,
    ) -> bool:
        """Persist result, its audit row and (Phase 2) its alert atomically. Returns False on
        idempotency conflict."""
        from sqlalchemy.exc import IntegrityError

        with self._lock:
            try:
                with self.session() as s:
                    s.add(
                        ResultRow(
                            screening_id=screening_id,
                            tenant_id=tenant_id,
                            idempotency_key=idempotency_key,
                            input_hash=input_hash,
                            decision=decision,
                            result_json=result_json,
                            redacted=int(redacted),
                            created_at=created_at,
                        )
                    )
                    s.flush()
                    self._append_audit(
                        s, tenant_id, "screening", screening_id, audit_payload, created_at
                    )
                    if alert is not None:
                        s.add(AlertRow(**alert))
                return True
            except IntegrityError:
                return False

    # ------------------------------------------------------------------ audit
    def _append_audit(
        self,
        s: Session,
        tenant_id: str,
        event_type: str,
        ref_id: str | None,
        payload: dict[str, Any],
        created_at: datetime,
    ) -> AuditRow:
        stmt = select(AuditHead).where(AuditHead.id == 1)
        if self.is_postgres:
            stmt = stmt.with_for_update()
        head = s.scalar(stmt)
        if head is None:
            head = AuditHead(id=1, last_hash=GENESIS_HASH, last_seq=0)
            s.add(head)
            s.flush()
        body = canonical_json(
            {
                "tenant_id": tenant_id,
                "event_type": event_type,
                "ref_id": ref_id,
                "created_at": created_at.isoformat(),
                "payload": payload,
            }
        )
        row = AuditRow(
            tenant_id=tenant_id,
            event_type=event_type,
            ref_id=ref_id,
            created_at=created_at,
            payload_json=body,
            prev_hash=head.last_hash,
            row_hash=chain_hash(head.last_hash, body),
        )
        s.add(row)
        s.flush()
        head.last_hash = row.row_hash
        head.last_seq = row.seq
        return row

    def append_audit(
        self, tenant_id: str, event_type: str, ref_id: str | None, payload: dict[str, Any]
    ) -> None:
        with self._lock, self.session() as s:
            self._append_audit(s, tenant_id, event_type, ref_id, payload, datetime.now(UTC))

    def verify_chain(self) -> tuple[bool, int | None, int]:
        """Recompute the chain. Returns (ok, first_bad_seq, rows_checked)."""
        prev = GENESIS_HASH
        checked = 0
        with self.session() as s:
            for row in s.scalars(select(AuditRow).order_by(AuditRow.seq)):
                checked += 1
                if row.prev_hash != prev or chain_hash(prev, row.payload_json) != row.row_hash:
                    return False, row.seq, checked
                prev = row.row_hash
            head = s.scalar(select(AuditHead).where(AuditHead.id == 1))
            if head is not None and head.last_hash != prev:
                return False, head.last_seq, checked  # tail truncation
        return True, None, checked

    # ------------------------------------------------------------------ retention
    def purge_expired(self, retention_days: int, now: datetime | None = None) -> int:
        """Redact input values of results older than the retention period; keep decisions."""
        from swift_screening.storage.redact import redact_result_json

        cutoff = (now or datetime.now(UTC)) - timedelta(days=retention_days)
        n = 0
        with self.session() as s:
            rows = s.scalars(select(ResultRow).where(ResultRow.redacted == 0))
            for row in rows:
                created = (
                    row.created_at if row.created_at.tzinfo else row.created_at.replace(tzinfo=UTC)
                )
                if created < cutoff:
                    row.result_json = redact_result_json(row.result_json)
                    row.redacted = 1
                    n += 1
        return n


# ---------------------------------------------------------------------- phase 2 persistence
class Phase2Store:
    """Alerts, feedback and batch jobs. Every state change of an alert writes an audit row in
    the same transaction (new event types; the screening audit payload is unchanged)."""

    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------------ alerts
    def list_alerts(
        self,
        tenant_id: str,
        *,
        statuses: list[str] | None = None,
        decision: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        with self.db.session() as s:
            q = select(AlertRow).where(AlertRow.tenant_id == tenant_id)
            if statuses:
                q = q.where(AlertRow.status.in_(statuses))
            if decision:
                q = q.where(AlertRow.decision == decision)
            q = q.order_by(AlertRow.created_at.desc()).limit(limit).offset(offset)
            return [row_dict(r) for r in s.scalars(q)]

    def get_alert(self, tenant_id: str, alert_id: str) -> dict[str, Any] | None:
        with self.db.session() as s:
            row = s.get(AlertRow, alert_id)
            return row_dict(row) if row is not None and row.tenant_id == tenant_id else None

    def alert_for_screening(self, tenant_id: str, screening_id: str) -> dict[str, Any] | None:
        with self.db.session() as s:
            row = s.scalar(select(AlertRow).where(AlertRow.screening_id == screening_id))
            return row_dict(row) if row is not None and row.tenant_id == tenant_id else None

    def transition_alert(
        self,
        tenant_id: str,
        alert_id: str,
        *,
        expect_status: set[str],
        changes: dict[str, Any],
        audit_event: str,
        audit_payload: dict[str, Any],
        feedback: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Compare-and-set on status. Returns the updated alert, or None if the alert is not
        in an expected status any more (concurrent change)."""
        now = datetime.now(UTC)
        with self.db._lock, self.db.session() as s:
            q = select(AlertRow).where(AlertRow.alert_id == alert_id)
            if self.db.is_postgres:
                q = q.with_for_update()
            row = s.scalar(q)
            if row is None or row.tenant_id != tenant_id or row.status not in expect_status:
                return None
            for k, v in changes.items():
                setattr(row, k, v)
            row.updated_at = now
            for fb in feedback or []:
                s.add(FeedbackRow(**fb))
            s.flush()
            self.db._append_audit(s, tenant_id, audit_event, alert_id, audit_payload, now)
            return row_dict(row)

    # ------------------------------------------------------------------ feedback
    def add_feedback(self, rows: list[dict[str, Any]], audit_payload: dict[str, Any]) -> None:
        now = datetime.now(UTC)
        with self.db._lock, self.db.session() as s:
            for fb in rows:
                s.add(FeedbackRow(**fb))
            s.flush()
            self.db._append_audit(
                s, rows[0]["tenant_id"], "feedback", rows[0]["screening_id"], audit_payload, now
            )

    def list_feedback(self, tenant_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        with self.db.session() as s:
            q = (
                select(FeedbackRow)
                .where(FeedbackRow.tenant_id == tenant_id)
                .order_by(FeedbackRow.created_at.desc())
                .limit(limit)
            )
            return [row_dict(r) for r in s.scalars(q)]

    # ------------------------------------------------------------------ batch jobs
    def create_job(self, row: dict[str, Any]) -> None:
        with self.db.session() as s:
            s.add(BatchJobRow(**row))

    def update_job(self, job_id: str, **changes: Any) -> None:
        with self.db.session() as s:
            row = s.get(BatchJobRow, job_id)
            if row is not None:
                for k, v in changes.items():
                    setattr(row, k, v)

    def add_job_item(self, job_id: str, item: dict[str, Any], processed: int) -> None:
        with self.db.session() as s:
            s.add(BatchItemRow(job_id=job_id, **item))
            row = s.get(BatchJobRow, job_id)
            if row is not None:
                row.processed = processed

    def get_job(self, tenant_id: str, job_id: str) -> dict[str, Any] | None:
        with self.db.session() as s:
            row = s.get(BatchJobRow, job_id)
            return row_dict(row) if row is not None and row.tenant_id == tenant_id else None

    def job_items(self, job_id: str, *, limit: int = 1000, offset: int = 0) -> list[dict[str, Any]]:
        with self.db.session() as s:
            q = (
                select(BatchItemRow)
                .where(BatchItemRow.job_id == job_id)
                .order_by(BatchItemRow.item_index)
                .limit(limit)
                .offset(offset)
            )
            out = []
            for r in s.scalars(q):
                d = row_dict(r)
                d["reason_codes"] = json.loads(d["reason_codes"])
                d.pop("id", None)
                d.pop("job_id", None)
                out.append(d)
            return out

    def job_counts(self, job_id: str) -> dict[str, int]:
        from sqlalchemy import func

        with self.db.session() as s:
            q = (
                select(BatchItemRow.decision, func.count())
                .where(BatchItemRow.job_id == job_id)
                .group_by(BatchItemRow.decision)
            )
            return {d: int(n) for d, n in s.execute(q)}

    def unfinished_jobs(self) -> list[str]:
        with self.db.session() as s:
            q = select(BatchJobRow.job_id).where(BatchJobRow.state.in_(["queued", "running"]))
            return list(s.scalars(q))
