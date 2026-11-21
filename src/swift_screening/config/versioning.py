"""Config versioning and safe reload (Agent.md Phase 3, task 9; scenario L.12).

* Every tenant config that becomes active is recorded as a **signed, versioned record**
  (``config_versions`` table + an audit-log row): ``config_version`` (the hash every result
  already carries), the previous version, the canonical JSON and an HMAC-SHA256 signature
  (key: ``SWIFT_SCREENING_CONFIG_SIGNING_KEY``; a development key is used, and reported as
  ``key_id=dev-unsigned``, when none is set).
* ``reload()`` re-reads the YAML. An invalid file keeps the **last good config** and raises a
  ``CONFIG_RELOAD_FAILED`` alert. A change that *lowers* sensitivity for a tenant is only applied
  when a compliance approval for that exact new ``config_version`` is in the audit log;
  otherwise the last good config stays and ``CONFIG_APPROVAL_REQUIRED`` is raised. The approver
  must be listed in the *currently active* config, so nobody approves a change by editing the
  file that grants them the right.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog

from swift_screening.config.models import AppConfig, TenantConfig, load_config
from swift_screening.evolution.sensitivity import Change, classify, overall
from swift_screening.health import alerts as ops
from swift_screening.health.alerts import OpsAlerts

log = structlog.get_logger("swift_screening.config")
DEV_KEY = b"swift-screening-dev-config-key"


class ApprovalError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def canonical_tenant_json(tenant: TenantConfig) -> str:
    data = tenant.model_dump(mode="json", exclude={"api_key_sha256"})
    data["batch"].pop("webhook_secret", None)
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def sign(text: str, key: bytes) -> str:
    return hmac.new(key, text.encode(), hashlib.sha256).hexdigest()


class ConfigManager:
    def __init__(
        self,
        path: str | Path | None,
        config: AppConfig,
        *,
        db: Any = None,
        alerts: OpsAlerts | None = None,
        signing_key: str | None = None,
        on_swap: Callable[[AppConfig], None] | None = None,
    ) -> None:
        self.path = Path(path) if path is not None else None
        self.current = config
        self.db = db
        self.alerts = alerts or OpsAlerts(db)
        self.key = signing_key.encode() if signing_key else DEV_KEY
        self.key_id = (
            "hmac-" + hashlib.sha256(self.key).hexdigest()[:8] if signing_key else "dev-unsigned"
        )
        self.on_swap = on_swap
        self._lock = threading.Lock()
        self._mtime: float | None = self._stat()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_reload: dict[str, Any] | None = None

    def _stat(self) -> float | None:
        try:
            return self.path.stat().st_mtime if self.path is not None else None
        except OSError:
            return None

    def _store(self) -> Any:
        from swift_screening.storage.phase3 import Phase3Store

        return Phase3Store(self.db) if self.db is not None else None

    # ------------------------------------------------------------------ versions
    def record(self, config: AppConfig | None = None, source: str = "startup") -> list[str]:
        """Record (sign) every tenant's active config version. Returns newly recorded ones."""
        store = self._store()
        if store is None:
            return []
        config = config or self.current
        new: list[str] = []
        for t in config.tenants:
            previous = [r for r in store.config_versions(t.tenant_id)]
            prev_version = previous[-1]["config_version"] if previous else None
            text = canonical_tenant_json(t)
            created = store.record_config_version(
                {
                    "tenant_id": t.tenant_id,
                    "config_version": t.config_version,
                    "previous_version": prev_version,
                    "config_json": text,
                    "signature": sign(text, self.key),
                    "key_id": self.key_id,
                    "source": source,
                    "created_at": datetime.now(UTC),
                },
                {
                    "config_version": t.config_version,
                    "previous_version": prev_version,
                    "key_id": self.key_id,
                    "source": source,
                },
            )
            if created:
                new.append(f"{t.tenant_id}:{t.config_version}")
        return new

    def verify(self) -> dict[str, Any]:
        """Re-check every recorded signature (tampered or foreign-key records are reported)."""
        store = self._store()
        if store is None:
            return {"ok": True, "checked": 0, "bad": []}
        bad = []
        rows = store.config_versions()
        for r in rows:
            if r["key_id"] != self.key_id or not hmac.compare_digest(
                r["signature"], sign(r["config_json"], self.key)
            ):
                bad.append(f"{r['tenant_id']}:{r['config_version']}")
        return {"ok": not bad, "checked": len(rows), "bad": bad}

    # ------------------------------------------------------------------ approvals
    def approve(
        self, tenant_id: str, config_version: str, approver_id: str, reason: str
    ) -> dict[str, Any]:
        """Record a compliance approval for a (sensitivity-lowering) config version."""
        store = self._store()
        if store is None:
            raise ApprovalError(503, "approvals need a database")
        tenant = self.current.tenant(tenant_id)
        if tenant is None:
            raise ApprovalError(404, "unknown tenant")
        if approver_id not in tenant.governance.compliance_approvers:
            raise ApprovalError(
                403, "approver is not a compliance approver in the active configuration"
            )
        if len(reason.strip()) < 3:
            raise ApprovalError(422, "a reason is required")
        payload = {"config_version": config_version, "approver_id": approver_id, "reason": reason}
        self.db.append_audit(tenant_id, "config_approved", config_version, payload)
        return payload

    def approved(self, tenant_id: str, config_version: str) -> bool:
        store = self._store()
        if store is None:
            return False
        rows = store.audit_events(
            tenant_id=tenant_id, event_type="config_approved", ref_id=config_version
        )
        return bool(rows)

    # ------------------------------------------------------------------ reload (L.12)
    def diff(self, new: AppConfig) -> dict[str, list[Change]]:
        out: dict[str, list[Change]] = {}
        for t in new.tenants:
            out[t.tenant_id] = classify(self.current.tenant(t.tenant_id), t)
        for t in self.current.tenants:
            if new.tenant(t.tenant_id) is None:
                out[t.tenant_id] = [
                    Change("tenant", t.tenant_id, None, "neutral", "tenant removed")
                ]
        return out

    def reload(self) -> dict[str, Any]:
        """Load the config file again. Never leaves the service without a valid config."""
        with self._lock:
            if self.path is None:
                return {"applied": False, "reason": "no config file"}
            try:
                new = load_config(self.path)
            except Exception as exc:
                self.alerts.raise_alert(
                    ops.CONFIG_RELOAD_FAILED,
                    f"config reload failed ({type(exc).__name__}); last good config kept",
                    key="config_reload",
                    severity="critical",
                    details={"error": str(exc)[:500]},
                )
                self.last_reload = {"applied": False, "reason": "invalid", "error": str(exc)[:500]}
                return self.last_reload
            changes = self.diff(new)
            blocked = []
            for tenant_id, chs in changes.items():
                t = new.tenant(tenant_id)
                if (
                    t is not None
                    and overall(chs) == "lowering"
                    and not self.approved(tenant_id, t.config_version)
                ):
                    blocked.append(
                        {
                            "tenant_id": tenant_id,
                            "config_version": t.config_version,
                            "changes": [c.as_dict() for c in chs if c.direction == "lowering"],
                        }
                    )
            if blocked:
                self.alerts.raise_alert(
                    ops.CONFIG_APPROVAL_REQUIRED,
                    "config change lowers sensitivity without a compliance approval; last good "
                    "config kept. Approve with `swift-screening config approve`",
                    key="config_approval",
                    severity="critical",
                    details={"blocked": blocked},
                )
                self.last_reload = {
                    "applied": False,
                    "reason": "approval_required",
                    "blocked": blocked,
                }
                return self.last_reload
            changed = any(changes.values())
            if changed:
                self.current = new
                if self.on_swap is not None:
                    self.on_swap(new)
                recorded = self.record(new, source="reload")
            else:
                recorded = []
            self.last_reload = {
                "applied": changed,
                "reason": "ok" if changed else "unchanged",
                "recorded": recorded,
                "changes": {k: [c.as_dict() for c in v] for k, v in changes.items() if v},
            }
            log.info("config_reloaded", applied=changed, recorded=recorded)
            return self.last_reload

    def check_file(self) -> dict[str, Any] | None:
        """Reload if the file changed on disk since the last check."""
        mtime = self._stat()
        if mtime is None or mtime == self._mtime:
            return None
        self._mtime = mtime
        return self.reload()

    def watch(self, interval_s: float) -> None:
        if self._thread is not None:
            return

        def loop() -> None:
            while not self._stop.wait(interval_s):
                try:
                    self.check_file()
                except Exception as exc:
                    log.error("config_watch_error", error_type=type(exc).__name__)

        self._thread = threading.Thread(target=loop, name="config-watch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
