"""Drift monitoring (Agent.md Phase 3, task 4; scenario M.3).

Compares a *current* window of stored screening results with a *baseline* window, per segment:
every corridor (``DE->SG``, from ``ScreeningResult.corridor``) and every message type. For each
segment with enough volume in both windows it reports

* alert rate (share of REVIEW/BLOCK) and the current/baseline ratio -> ``DRIFT_ALERT_RATE``
  when the ratio reaches ``drift.alert_rate_ratio`` (default 2.0, "alert rate doubles");
* risk-score distribution shift as PSI (population stability index over fixed bins) ->
  ``DRIFT_SCORE_DISTRIBUTION`` above ``drift.psi_threshold``;
* hit mix (which lists / reason codes) as Jensen-Shannon distance ->
  ``DRIFT_HIT_MIX`` above ``drift.hit_mix_threshold``.

Pure Python over the results table (no payment data is read beyond decisions, scores, reason
codes and list ids). The report shape is close to an Evidently data-drift report so one can be
generated from the same windows later (see docs/adr/0004).
"""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from swift_screening.config.models import TenantConfig
from swift_screening.health import alerts as ops
from swift_screening.health.alerts import OpsAlerts
from swift_screening.observability import metrics
from swift_screening.storage.db import Database, ResultRow

BINS = [0.0, 0.5, 0.82, 0.9, 0.95, 0.98, 1.0001]
EPS = 1e-4


@dataclass
class Window:
    n: int = 0
    alerts: int = 0
    scores: list[float] = field(default_factory=list)
    mix: Counter[str] = field(default_factory=Counter)

    def add(self, r: dict[str, Any]) -> None:
        self.n += 1
        if r.get("decision") != "PASS":
            self.alerts += 1
        rs = r.get("risk_score")
        self.scores.append(float(rs) if rs is not None else 0.0)
        for h in r.get("hits") or []:
            self.mix[f"list:{h.get('matched_entry', {}).get('list')}"] += 1
        for code in r.get("reason_codes") or []:
            self.mix[f"reason:{code}"] += 1

    @property
    def alert_rate(self) -> float:
        return self.alerts / self.n if self.n else 0.0


def _hist(scores: list[float]) -> list[float]:
    counts = [0] * (len(BINS) - 1)
    for s in scores:
        for i in range(len(BINS) - 1):
            if BINS[i] <= s < BINS[i + 1]:
                counts[i] += 1
                break
    total = sum(counts) or 1
    return [max(c / total, EPS) for c in counts]


def psi(baseline: list[float], current: list[float]) -> float:
    b, c = _hist(baseline), _hist(current)
    return sum((ci - bi) * math.log(ci / bi) for bi, ci in zip(b, c, strict=True))


def js_distance(a: Counter[str], b: Counter[str]) -> float:
    keys = set(a) | set(b)
    if not keys:
        return 0.0
    ta, tb = sum(a.values()) or 1, sum(b.values()) or 1
    p = {k: a[k] / ta for k in keys}
    q = {k: b[k] / tb for k in keys}
    m = {k: (p[k] + q[k]) / 2 for k in keys}

    def kl(x: dict[str, float]) -> float:
        return sum(x[k] * math.log2(x[k] / m[k]) for k in keys if x[k] > 0)

    return math.sqrt(max(0.0, (kl(p) + kl(q)) / 2))


def _rows(db: Database, tenant_id: str, since: datetime) -> list[tuple[datetime, dict[str, Any]]]:
    with db.session() as s:
        q = select(ResultRow.created_at, ResultRow.result_json).where(
            ResultRow.tenant_id == tenant_id, ResultRow.created_at >= since
        )
        out = []
        for created, body in s.execute(q):
            created = created if created.tzinfo else created.replace(tzinfo=UTC)
            out.append((created, json.loads(body)))
        return out


def drift_report(
    db: Database,
    tenant: TenantConfig,
    *,
    now: datetime | None = None,
    window_hours: float = 24.0,
    baseline_hours: float = 24.0 * 7,
    alerts: OpsAlerts | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    cur_start = now - timedelta(hours=window_hours)
    base_start = cur_start - timedelta(hours=baseline_hours)
    cur: dict[str, Window] = defaultdict(Window)
    base: dict[str, Window] = defaultdict(Window)
    for created, r in _rows(db, tenant.tenant_id, base_start):
        if r.get("idempotent_replay"):
            continue
        segs = [f"corridor:{r.get('corridor') or 'unknown'}", f"type:{r.get('message_type')}"]
        target = cur if created >= cur_start else base
        for seg in segs:
            target[seg].add(r)
    s = tenant.drift
    segments = []
    raised: list[dict[str, Any]] = []
    for seg in sorted(set(cur) | set(base)):
        c, b = cur.get(seg, Window()), base.get(seg, Window())
        row: dict[str, Any] = {
            "segment": seg,
            "current": {"n": c.n, "alert_rate": round(c.alert_rate, 4)},
            "baseline": {"n": b.n, "alert_rate": round(b.alert_rate, 4)},
            "judged": c.n >= s.min_volume and b.n >= s.min_volume,
            "alerts": [],
        }
        if row["judged"]:
            ratio = c.alert_rate / b.alert_rate if b.alert_rate else (math.inf if c.alerts else 1.0)
            row["alert_rate_ratio"] = round(ratio, 3) if math.isfinite(ratio) else None
            row["psi"] = round(psi(b.scores, c.scores), 4)
            row["hit_mix_js"] = round(js_distance(b.mix, c.mix), 4)
            metrics.DRIFT_ALERT_RATE.labels(tenant.tenant_id, seg).set(
                ratio if math.isfinite(ratio) else 1e9
            )
            checks = (
                (
                    ratio >= s.alert_rate_ratio and c.alerts > 0,
                    ops.DRIFT_ALERT_RATE,
                    f"alert rate {b.alert_rate:.1%} -> {c.alert_rate:.1%} (x{ratio:.1f})",
                ),
                (
                    row["psi"] >= s.psi_threshold,
                    ops.DRIFT_SCORE_DISTRIBUTION,
                    f"risk-score PSI {row['psi']}",
                ),
                (
                    row["hit_mix_js"] >= s.hit_mix_threshold,
                    ops.DRIFT_HIT_MIX,
                    f"hit-mix JS distance {row['hit_mix_js']}",
                ),
            )
            for fired, kind, msg in checks:
                if fired:
                    row["alerts"].append(kind)
                    if alerts is not None:
                        raised.append(
                            alerts.raise_alert(
                                kind,
                                f"{seg}: {msg}",
                                key=f"{tenant.tenant_id}:{kind}:{seg}",
                                tenant_id=tenant.tenant_id,
                                details={
                                    "segment": seg,
                                    "current": row["current"],
                                    "baseline": row["baseline"],
                                },
                            )
                        )
        segments.append(row)
    return {
        "tenant_id": tenant.tenant_id,
        "generated_at": now.isoformat(),
        "window": {
            "current_from": cur_start.isoformat(),
            "baseline_from": base_start.isoformat(),
            "until": now.isoformat(),
        },
        "thresholds": s.model_dump(),
        "segments": segments,
        "drifting": [r["segment"] for r in segments if r["alerts"]],
        "alerts_raised": len(raised),
    }
