"""Batch API worker: job queue -> per-item screening -> signed webhook with retries.

* Every item goes through the normal screening path, so each gets its own persisted, audited
  result (and alert). A malformed item never fails the job: it gets a fail-closed REVIEW with
  ``PARSE_FAILED`` (K.2).
* Unscreened items are kept in ``batch_payloads`` until each is screened (then deleted), so a
  job interrupted by a worker crash or restart **resumes** on first use (L.5). Items already
  screened are found by their idempotency key (same input, tenant, config and the job's list
  versions), so a resumed job writes no duplicate result or audit row. Stateless tenants never
  store a body: their interrupted jobs are marked ``failed`` instead.
* The webhook body is signed: ``X-Swift-Screening-Signature: t=<unix>,v1=<hex>`` where
  ``v1 = HMAC-SHA256(secret, f"{t}.{body}")`` (K.4). Delivery retries with exponential backoff;
  the job stays queryable whatever happens to the webhook (K.3).
* Webhook hosts must be on the tenant's allow-list (no SSRF to arbitrary internal hosts).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

import httpx
import structlog

from swift_screening.config.models import TenantConfig
from swift_screening.decision.reason_codes import ReasonCode
from swift_screening.health import alerts as ops
from swift_screening.storage.db import Phase2Store
from swift_screening.storage.phase3 import Phase3Store

log = structlog.get_logger("swift_screening.batch")
SIGNATURE_HEADER = "X-Swift-Screening-Signature"
SIGNATURE_TOLERANCE_S = 300
FORMATS = {"MT", "MX", "ENTITY"}


class BatchError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


@dataclass(slots=True)
class BatchItem:
    format: str
    message: str | None = None
    entity: dict[str, Any] | None = None
    ref: str | None = None


def sign_payload(secret: str, body: bytes, timestamp: int | None = None) -> str:
    t = int(time.time()) if timestamp is None else timestamp
    mac = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={t},v1={mac}"


def verify_signature(
    secret: str,
    body: bytes,
    header: str,
    *,
    now: int | None = None,
    tolerance_s: int = SIGNATURE_TOLERANCE_S,
) -> bool:
    """Receiver-side check (constant-time compare, replay window)."""
    try:
        parts = dict(p.split("=", 1) for p in header.split(","))
        t = int(parts["t"])
        given = parts["v1"]
    except (ValueError, KeyError):
        return False
    if abs((int(time.time()) if now is None else now) - t) > tolerance_s:
        return False
    expected = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, given)


def check_webhook_url(url: str, tenant: TenantConfig) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise BatchError(422, "webhook_url must be an http(s) URL")
    allowed = {h.lower() for h in tenant.batch.webhook_allowed_hosts}
    if parsed.hostname.lower() not in allowed:
        raise BatchError(422, "webhook host is not on the tenant's allow-list")
    if not tenant.batch.webhook_secret:
        raise BatchError(422, "no webhook secret configured for this tenant")


class BatchProcessor:
    def __init__(
        self,
        service: Any,  # ScreeningService
        *,
        workers: int = 2,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if service.db is None:
            raise ValueError("batch processing needs a database")
        self.service = service
        self.store = Phase2Store(service.db)
        self.p3 = Phase3Store(service.db)
        self._payloads: dict[str, dict[str, Any]] = {}
        self.transport = transport
        self.sleep = sleep
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="batch")
        self._futures: dict[str, Future[None]] = {}
        self._lock = threading.Lock()
        self._recovered = False

    def _recover(self) -> None:
        """Mark jobs left queued/running by a previous process as failed (their payloads were
        in memory). Done on first use, so building the app does not touch the database."""
        with self._lock:
            if self._recovered:
                return
            self._recovered = True
        for job_id in self.store.unfinished_jobs():
            with self._lock:
                if job_id in self._futures:  # running in this process
                    continue
            meta = self.p3.job_meta(job_id)
            if meta is not None:
                self.service.alerts.raise_alert(
                    ops.BATCH_JOB_RESUMED,
                    f"batch job {job_id} was interrupted; resuming its unscreened items",
                    key=f"resume:{job_id}",
                    details={"job_id": job_id},
                )
                with self._lock:
                    self._futures[job_id] = self._executor.submit(self._run, job_id)
                continue
            self.store.update_job(
                job_id,
                state="failed",
                error="interrupted by a restart; resubmit the batch",
                finished_at=datetime.now(UTC),
            )

    # ------------------------------------------------------------------ API
    def submit(
        self, tenant: TenantConfig, items: list[BatchItem], webhook_url: str | None = None
    ) -> str:
        self._recover()
        if not items:
            raise BatchError(422, "items must not be empty")
        if len(items) > tenant.batch.max_items:
            raise BatchError(413, f"at most {tenant.batch.max_items} items per batch")
        if webhook_url:
            check_webhook_url(webhook_url, tenant)
        job_id = f"job_{uuid.uuid4().hex[:20]}"
        self.store.create_job(
            {
                "job_id": job_id,
                "tenant_id": tenant.tenant_id,
                "state": "queued",
                "total": len(items),
                "processed": 0,
                "webhook_url": webhook_url,
                "webhook_state": "pending" if webhook_url else None,
                "webhook_attempts": 0,
                "created_at": datetime.now(UTC),
            }
        )
        versions, _ = self.service.resolve_versions(tenant)
        if not (tenant.stateless or tenant.public_mode):
            self.p3.save_payloads(
                job_id,
                [
                    {"format": i.format, "message": i.message, "entity": i.entity, "ref": i.ref}
                    for i in items
                ],
                versions,
                webhook_url,
            )
        with self._lock:
            self._payloads[job_id] = {
                "tenant_id": tenant.tenant_id,
                "items": items,
                "webhook": webhook_url,
                "versions": versions,
            }
            self._futures[job_id] = self._executor.submit(self._run, job_id)
        return job_id

    def wait(self, job_id: str, timeout: float | None = None) -> None:
        with self._lock:
            fut = self._futures.get(job_id)
        if fut is not None:
            fut.result(timeout=timeout)

    def status(
        self, tenant: TenantConfig, job_id: str, *, limit: int = 1000, offset: int = 0
    ) -> dict[str, Any] | None:
        self._recover()
        job = self.store.get_job(tenant.tenant_id, job_id)
        if job is None:
            return None
        for k in ("created_at", "finished_at"):
            if job.get(k) is not None:
                v = job[k]
                job[k] = (v if v.tzinfo else v.replace(tzinfo=UTC)).isoformat()
        job.pop("tenant_id", None)
        job["counts"] = self.store.job_counts(job_id)
        job["items"] = self.store.job_items(job_id, limit=limit, offset=offset)
        return job

    def shutdown(self, *, wait: bool = False) -> None:
        """Stop the worker. Queued jobs are cancelled (and marked failed on next start-up);
        ``wait=True`` also lets a running job finish first."""
        self._executor.shutdown(wait=wait, cancel_futures=True)

    # ------------------------------------------------------------------ worker
    def _load(self, job_id: str) -> dict[str, Any] | None:
        """The job's items: from memory (just submitted) or from the database (resumed)."""
        with self._lock:
            payload = self._payloads.pop(job_id, None)
        if payload is not None:
            payload["indexed"] = list(enumerate(payload["items"]))
            return payload
        meta = self.p3.job_meta(job_id)
        job = self._job_tenant(job_id)
        if meta is None or job is None:
            return None
        done = self.p3.done_item_indexes(job_id)
        items = [
            (i, BatchItem(d.get("format", ""), d.get("message"), d.get("entity"), d.get("ref")))
            for i, d in self.p3.pending_payloads(job_id)
            if i not in done
        ]
        return {
            "tenant_id": job,
            "items": [it for _, it in items],
            "indexed": items,
            "webhook": meta["webhook_url"],
            "versions": meta["list_versions"],
            "resumed": True,
        }

    def _job_tenant(self, job_id: str) -> str | None:
        from swift_screening.storage.db import BatchJobRow

        with self.service.db.session() as s:
            row = s.get(BatchJobRow, job_id)
            return row.tenant_id if row is not None else None

    def _run(self, job_id: str) -> None:
        payload = self._load(job_id)
        if payload is None:
            self.store.update_job(
                job_id, state="failed", error="payload lost", finished_at=datetime.now(UTC)
            )
            return
        tenant = self.service.config.tenant(payload["tenant_id"])
        try:
            self.store.update_job(job_id, state="running")
            done = len(self.p3.done_item_indexes(job_id)) if payload.get("resumed") else 0
            for i, item in payload["indexed"]:
                versions = payload.get("versions")
                result = self._existing(item, tenant, versions) if payload.get("resumed") else None
                row = (
                    self._screen_item(i, item, tenant)
                    if result is None
                    else result | {"item_index": i}
                )
                done += 1
                self.store.add_job_item(job_id, row, done)
                self.p3.drop_payload(job_id, i)
            self.p3.drop_job_payloads(job_id)
            self.store.update_job(job_id, state="completed", finished_at=datetime.now(UTC))
        except Exception as exc:  # storage down mid-job: the job reports it, never hangs
            log.error("batch_failed", job_id=job_id, error_type=type(exc).__name__)
            self.store.update_job(
                job_id, state="failed", error=type(exc).__name__, finished_at=datetime.now(UTC)
            )
        finally:
            payload["items"] = []  # drop message bodies as soon as possible
        if payload.get("webhook"):
            self._deliver(job_id, tenant, payload["webhook"])

    def _existing(
        self, item: BatchItem, tenant: TenantConfig, versions: dict[str, str] | None
    ) -> dict[str, Any] | None:
        """A resumed item that was already screened before the crash (but not yet recorded in
        the job): reuse that result instead of screening it again."""
        import dataclasses

        fmt = (item.format or "").upper()
        if versions is None or fmt not in FORMATS:
            return None
        if fmt == "ENTITY":
            req = self._entity_request(item)
            if req is None:
                return None
            raw = json.dumps(dataclasses.asdict(req), sort_keys=True, default=str).encode()
        elif item.message:
            raw = item.message.encode("utf-8", "surrogatepass")
        else:
            return None
        r = self.service.find_idempotent(fmt, raw, tenant, versions)
        if r is None:
            return None
        return {
            "ref": item.ref,
            "screening_id": r.screening_id,
            "decision": r.decision.value,
            "reason_codes": json.dumps(r.reason_codes),
            "error": None,
        }

    @staticmethod
    def _entity_request(item: BatchItem) -> Any:
        from swift_screening.service import EntityRequest

        e = item.entity
        if not e or not str(e.get("name") or "").strip():
            return None
        idents = e.get("identifiers") or []
        return EntityRequest(
            name=str(e["name"])[:500],
            country=e.get("country"),
            date_of_birth=e.get("date_of_birth"),
            entity_type=str(e.get("entity_type") or "unknown"),
            identifiers=[
                {str(k): str(v) for k, v in d.items()} for d in idents if isinstance(d, dict)
            ],
        )

    def _screen_item(self, i: int, item: BatchItem, tenant: TenantConfig) -> dict[str, Any]:

        fmt = (item.format or "").upper()
        try:
            if fmt == "MT" and item.message:
                r = self.service.screen_mt(item.message, tenant)
            elif fmt == "MX" and item.message:
                r = self.service.screen_mx(item.message, tenant)
            elif fmt == "ENTITY" and (req := self._entity_request(item)) is not None:
                r = self.service.screen_entity(req, tenant)
            else:
                raise ValueError("invalid item: unknown format or missing message/entity")
            error = None
        except ValueError as exc:  # K.2: invalid item -> fail-closed REVIEW, job continues
            body = json.dumps({"format": item.format, "ref": item.ref}).encode()
            r = self.service.fail_closed(
                fmt if fmt in FORMATS else "MT", body, tenant, ReasonCode.PARSE_FAILED
            )
            error = str(exc)
        return {
            "item_index": i,
            "ref": item.ref,
            "screening_id": r.screening_id,
            "decision": r.decision.value,
            "reason_codes": json.dumps(r.reason_codes),
            "error": error,
        }

    # ------------------------------------------------------------------ webhook
    def webhook_body(self, job_id: str, tenant: TenantConfig) -> bytes:
        job = self.status(tenant, job_id, limit=100_000) or {}
        body = {
            "event": "batch.completed" if job.get("state") == "completed" else "batch.failed",
            "job_id": job_id,
            "tenant_id": tenant.tenant_id,
            "state": job.get("state"),
            "total": job.get("total"),
            "processed": job.get("processed"),
            "counts": job.get("counts", {}),
            "items": [
                {
                    k: it[k]
                    for k in ("item_index", "ref", "screening_id", "decision", "reason_codes")
                }
                for it in job.get("items", [])
            ],
        }
        return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()

    def _deliver(self, job_id: str, tenant: TenantConfig, url: str) -> None:
        secret = tenant.batch.webhook_secret or ""
        body = self.webhook_body(job_id, tenant)
        attempts = 0
        last_error: str | None = None
        for attempt in range(1, tenant.batch.webhook_max_attempts + 1):
            attempts = attempt
            headers = {
                "Content-Type": "application/json",
                SIGNATURE_HEADER: sign_payload(secret, body),
                "X-Swift-Screening-Job": job_id,
                "X-Swift-Screening-Attempt": str(attempt),
            }
            try:
                with httpx.Client(
                    timeout=tenant.batch.webhook_timeout_s,
                    transport=self.transport,
                    follow_redirects=False,
                ) as c:
                    r = c.post(url, content=body, headers=headers)
                if 200 <= r.status_code < 300:
                    self.store.update_job(
                        job_id,
                        webhook_state="delivered",
                        webhook_attempts=attempt,
                        webhook_last_error=None,
                    )
                    return
                last_error = f"HTTP {r.status_code}"
            except httpx.HTTPError as exc:
                last_error = type(exc).__name__
            self.store.update_job(
                job_id,
                webhook_state="retrying",
                webhook_attempts=attempt,
                webhook_last_error=last_error,
            )
            if attempt < tenant.batch.webhook_max_attempts:
                self.sleep(tenant.batch.webhook_backoff_s * 2 ** (attempt - 1))
        log.warning("webhook_failed", job_id=job_id, attempts=attempts, error=last_error)
        self.store.update_job(
            job_id, webhook_state="failed", webhook_attempts=attempts, webhook_last_error=last_error
        )
