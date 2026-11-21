"""Frozen regression gate with the Phase 2 AI layer switched on (G.7 [R]).

Every case in cases.yaml is replayed with LLM extraction, semantic matching and the shadow
scorer on (LLM working and LLM down): recall and the expected minimum decision must hold.

It is replayed again with an adversarial *active* scorer that tries to push every hit to 0.0.
Per G.7 the recall floor is enforced and the candidate still produces at least REVIEW. (An
active scorer can lower a BLOCK to REVIEW, never below; Phase 2 runs the scorer in shadow
mode only, so this path is not reachable in production configuration.)
"""

from __future__ import annotations

from typing import Any

import pytest

from swift_screening.config.models import AppConfig, TenantConfig
from swift_screening.decision.models import Decision
from swift_screening.lists.store import ListStore
from swift_screening.llm.base import LLMError
from swift_screening.llm.providers import LocalHeuristicProvider, ScriptedLLMProvider
from swift_screening.service import ScreeningService
from tests.conftest import make_ai_config
from tests.regression.test_regression import CASES, run_case


class SuppressEverything:
    """A scorer that would drop every candidate if it were allowed to."""

    version = "adversarial"

    def score(self, hits: Any, entries: Any) -> list[float]:
        return [0.0] * len(hits)


@pytest.fixture(scope="module")
def cfg() -> AppConfig:
    return make_ai_config()


@pytest.fixture(scope="module")
def ai_tenant(cfg: AppConfig) -> TenantConfig:
    t = cfg.tenant("ai")
    assert t is not None
    return t


@pytest.fixture(scope="module")
def services(session_store: ListStore, cfg: AppConfig) -> dict[str, ScreeningService]:
    adversarial = ScreeningService(session_store, cfg, llm=LocalHeuristicProvider())
    adversarial.scorer = SuppressEverything()  # active slot, guarded by apply_scorer
    return {
        "llm": ScreeningService(session_store, cfg, llm=LocalHeuristicProvider()),
        "llm_down": ScreeningService(
            session_store, cfg, llm=ScriptedLLMProvider([LLMError("down")])
        ),
        "adversarial_scorer": adversarial,
    }


@pytest.mark.parametrize("mode", ["llm", "llm_down"])
@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_regression_case_with_ai_layer(
    services: dict[str, ScreeningService], ai_tenant: TenantConfig, case: dict[str, Any], mode: str
) -> None:
    r = run_case(services[mode], ai_tenant, case)
    hit = [h for h in r.hits if h.matched_entry.id == case["expect_entry"]]
    assert hit, f"{case['id']}: lost {case['expect_entry']} with the AI layer on ({mode})"
    assert r.decision.severity >= Decision(case["min_decision"]).severity


@pytest.mark.scenario("G.7")
@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_scorer_cannot_suppress_a_recall_floor_candidate(
    services: dict[str, ScreeningService], ai_tenant: TenantConfig, case: dict[str, Any]
) -> None:
    r = run_case(services["adversarial_scorer"], ai_tenant, case)
    hit = [h for h in r.hits if h.matched_entry.id == case["expect_entry"]]
    assert hit, f"{case['id']}: scorer suppressed {case['expect_entry']}"
    assert all(h.score is not None and h.score >= ai_tenant.thresholds.review for h in hit)
    assert r.decision.severity >= Decision.REVIEW.severity


def test_recall_benchmark_with_ai_layer(
    services: dict[str, ScreeningService], ai_tenant: TenantConfig
) -> None:
    """Same thresholds as the Phase 1 benchmark gate, with every AI feature on."""
    from swift_screening.synth.benchmark import run_benchmark

    res = run_benchmark(services["llm"], ai_tenant, negatives=300)
    assert res.recall == 1.0, res.report()
    assert res.fp_rate <= 0.01, res.report()
    assert res.hard_fp_rate <= 0.05, res.report()
