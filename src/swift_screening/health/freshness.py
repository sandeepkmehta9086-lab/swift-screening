"""List freshness guards (Agent.md Phase 3, task 2): scheduled refresh with retry/backoff, SLA
alerts, and the shrink-approval hand-off.

Sources are declared in a YAML file (``SWIFT_SCREENING_LIST_SOURCES``)::

    sources:
      - {list_id: OFAC_SDN, format: ofac}                      # connector default URL
      - {list_id: UN_CONSOLIDATED, format: un}
      - {list_id: MYBANK_INTERNAL, format: csv, list_type: internal, source: /data/internal.csv}

``ListRefresher.run_once`` refreshes each source (``refresh_list`` already retries with
exponential backoff and keeps the last good snapshot on any failure), then checks every list's
SLA. Failures raise ops alerts; nothing here ever *removes* a list or makes screening less strict:
a list that cannot be refreshed simply goes stale, and the tenant's ``stale_action`` (``hold``
forces REVIEW) applies (L.6).
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog
import yaml
from pydantic import BaseModel, Field

from swift_screening.config.models import AppConfig
from swift_screening.health import alerts as ops
from swift_screening.health.alerts import OpsAlerts
from swift_screening.lists.connectors.base import ListFetchError, ListFormatError
from swift_screening.lists.model import ListType
from swift_screening.lists.registry import FORMATS, connector_for, refresh_list
from swift_screening.lists.store import ListShrinkError, ListStore

log = structlog.get_logger("swift_screening.freshness")


class ListSourceSpec(BaseModel):
    list_id: str
    format: str
    source: str | None = None  # URL or path; None = the connector's default URL
    list_type: ListType = ListType.SANCTIONS
    max_shrink_ratio: float = Field(0.3, ge=0.0, le=1.0)


def load_sources(path: str | Path) -> list[ListSourceSpec]:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    specs = [ListSourceSpec.model_validate(s) for s in raw.get("sources", [])]
    for s in specs:
        if s.format not in FORMATS:
            raise ValueError(f"{s.list_id}: unknown format {s.format!r}")
    return specs


def strictest_sla(config: AppConfig, list_id: str) -> float:
    """A list shared by tenants is held to the shortest SLA any of them sets."""
    slas = [t.lists.sla_for(list_id) for t in config.tenants if list_id in t.lists.enabled]
    return min(slas) if slas else 36.0


class ListRefresher:
    def __init__(
        self,
        store: ListStore,
        sources: list[ListSourceSpec],
        alerts: OpsAlerts,
        config: Callable[[], AppConfig],
        *,
        retries: int = 3,
        backoff_seconds: float = 2.0,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        self.store = store
        self.sources = sources
        self.alerts = alerts
        self.config = config
        self.retries = retries
        self.backoff_seconds = backoff_seconds
        self.on_change = on_change
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_run: dict[str, Any] | None = None

    # ------------------------------------------------------------------ one cycle
    def refresh(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        changed = False
        for spec in self.sources:
            connector = connector_for(spec.format, spec.list_id, spec.list_type)
            try:
                diff = refresh_list(
                    self.store,
                    connector,
                    spec.source,
                    max_shrink_ratio=spec.max_shrink_ratio,
                    retries=self.retries,
                    backoff_seconds=self.backoff_seconds,
                )
                changed |= bool(diff.added or diff.removed or diff.changed)
                results.append(
                    {"list_id": spec.list_id, "status": "ok", "version": diff.to_version}
                )
            except ListShrinkError as exc:
                self.alerts.raise_alert(
                    ops.LIST_SHRINK_REJECTED,
                    f"{spec.list_id}: {exc}. Review it, then `swift-screening lists approve "
                    f"--list-id {spec.list_id} --approver <id> --reason <text>`",
                    key=f"shrink:{spec.list_id}",
                    severity="critical",
                    details={"list_id": spec.list_id},
                )
                results.append({"list_id": spec.list_id, "status": "rejected", "error": str(exc)})
            except (ListFetchError, ListFormatError, OSError, ValueError) as exc:
                self.alerts.raise_alert(
                    ops.LIST_REFRESH_FAILED,
                    f"{spec.list_id}: refresh failed after retries ({type(exc).__name__}); "
                    "last good snapshot kept",
                    key=f"refresh:{spec.list_id}",
                    details={"list_id": spec.list_id, "error": str(exc)[:300]},
                )
                results.append({"list_id": spec.list_id, "status": "failed", "error": str(exc)})
        if changed and self.on_change is not None:
            self.on_change()
        return results

    def check_sla(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Alert for every list past its SLA (or with a skewed clock). Returns the statuses."""
        now = now or datetime.now(UTC)
        cfg = self.config()
        out = []
        for list_id in self.store.list_ids():
            st = self.store.status(list_id, strictest_sla(cfg, list_id), now)
            out.append(st.model_dump(mode="json"))
            if st.clock_skew:
                self.alerts.raise_alert(
                    ops.LIST_CLOCK_SKEW,
                    f"{list_id}: refresh or publisher timestamp is in the future; clock skew "
                    "suspected, list treated as stale",
                    key=f"skew:{list_id}",
                    severity="critical",
                    details={"list_id": list_id},
                )
            elif st.stale:
                self.alerts.raise_alert(
                    ops.LIST_SLA_BREACH,
                    f"{list_id}: last successful refresh {st.age_hours} h ago exceeds the "
                    f"{st.sla_hours} h SLA",
                    key=f"sla:{list_id}",
                    severity="critical",
                    details={"list_id": list_id, "age_hours": st.age_hours},
                )
        return out

    def run_once(self, now: datetime | None = None) -> dict[str, Any]:
        result = {
            "refreshed": self.refresh(),
            "lists": self.check_sla(now),
            "at": (now or datetime.now(UTC)).isoformat(),
        }
        self.last_run = result
        return result

    # ------------------------------------------------------------------ background loop
    def start(self, interval_s: float) -> None:
        if self._thread is not None:
            return

        def loop() -> None:
            while not self._stop.is_set():
                try:
                    self.run_once()
                except Exception as exc:  # keep the scheduler alive whatever happens
                    log.error("list_refresher_error", error_type=type(exc).__name__)
                self._stop.wait(interval_s)

        self._thread = threading.Thread(target=loop, name="list-refresher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
