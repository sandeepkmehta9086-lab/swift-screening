"""FROZEN Phase 3 regression gate for the [R] scenarios L.2, L.6 and M.2.

Every frozen regression case (tests/regression/cases.yaml) is replayed under each fault: none may
ever come out PASS, and the promotion pipeline must refuse any model that would suppress one of
them. If this fails, fix the change - never the test (Agent.md section 0, rule 4).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from swift_screening.decision.models import Decision
from swift_screening.evolution import gates
from swift_screening.evolution.registry import ModelRegistry, RegistryError, compare_scorers
from swift_screening.health.faults import FAULTS
from swift_screening.lists.store import ListStore
from swift_screening.service import ScreeningService
from tests.conftest import make_config
from tests.regression.test_regression import CASES, run_case

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.scenario("L.2")
@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_index_unavailable_never_passes_a_frozen_case(
    store: ListStore, case: dict[str, Any]
) -> None:
    cfg = make_config()
    t = cfg.tenant("t1")
    assert t is not None
    svc = ScreeningService(store, cfg)
    FAULTS.inject("index", RuntimeError("index down"))
    r = run_case(svc, t, case)
    assert r.decision != Decision.PASS and "INDEX_UNAVAILABLE" in r.reason_codes


@pytest.mark.scenario("L.6")
@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_stale_lists_still_hit_every_frozen_case(store: ListStore, case: dict[str, Any]) -> None:
    for lid in store.list_ids():
        st = store.state(lid)
        st.last_success_at = datetime.now(UTC) - timedelta(days=30)
        store._write_state(st)
    for action in ("hold", "flag"):
        cfg = make_config()
        t = cfg.tenant("t1")
        assert t is not None
        t = t.model_copy(update={"lists": t.lists.model_copy(update={"stale_action": action})})
        r = run_case(ScreeningService(store, cfg), t, case)
        assert "LIST_STALE" in r.reason_codes
        assert any(h.matched_entry.id == case["expect_entry"] for h in r.hits), case["id"]
        assert r.decision.severity >= Decision(case["min_decision"]).severity


@pytest.mark.scenario("M.2")
def test_promotion_refuses_any_model_that_suppresses_a_frozen_case(tmp_path: Path) -> None:
    import json

    from swift_screening.matching.scorer import DEFAULT_MODEL

    reg = ModelRegistry(tmp_path / "registry", approvers=lambda: ["cco"])
    reg.ensure_seeded()
    suite = gates.suite(
        cases_file=ROOT / "tests/regression/cases.yaml",
        fixtures=ROOT / "fixtures/lists",
        quick=True,
    )
    assert len(suite.regression) == len(CASES)  # every frozen case is in the gate
    d = json.loads(DEFAULT_MODEL.read_text(encoding="utf-8"))
    d["bias"] -= 25.0  # suppresses everything
    d["version"] = "seeded-regression"
    reg.register("scorer", "seeded-regression", json.dumps(d), by="ds")
    report_id, report = compare_scorers(reg, "seeded-regression", suite=suite)
    assert not report["gates"]["regression_recall_100"]
    with pytest.raises(RegistryError):
        reg.promote(
            "scorer", "seeded-regression", report_id=report_id, approver_id="cco", reason="x y"
        )
    # and the shipped champion itself passes the same gate
    champion = reg.state("scorer")["champion"]
    _, ok = compare_scorers(reg, champion, suite=suite)
    assert ok["gates"]["regression_recall_100"]
