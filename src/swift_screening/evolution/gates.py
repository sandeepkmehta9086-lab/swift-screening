"""Promotion gates for precision-scorer models (Agent.md Phase 3, task 3; M.1, M.2, M.4).

A model is judged on what it *would* do if it were allowed to act: a hit it scores below
``suppress_below`` would be suppressed. The gates:

(a) **regression recall 100%**: no frozen regression case (``tests/regression/cases.yaml``) and
    no fixture-benchmark must-hit positive may be suppressed;
(b) **benchmark recall >= champion** on held-out synthetic entries (and the false-positive
    reduction is reported, the "precision" side);
(c) a recorded human sign-off (checked by the registry at promotion, not here).

The evaluation sets are built once per process (about 30 s for the full set; ``fixture_limit``
and ``synth_size`` give a smaller set for quick runs - the frozen regression cases are always
all included) and scoring is pure arithmetic over cached features.
"""

from __future__ import annotations

import itertools
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml

from swift_screening.lists.model import ListType
from swift_screening.lists.registry import connector_for, refresh_list
from swift_screening.lists.store import ListStore
from swift_screening.matching.index import WatchlistIndex
from swift_screening.service import EntityRequest
from swift_screening.synth.generator import PartySpec, mt103, mt202, mt202cov, pacs008, pacs009
from swift_screening.synth.scorer_data import (
    Case,
    _entity,
    _message,
    cases,
    fixture_cases,
    shadow_evaluate,
    synthetic_watchlist,
)

DEFAULT_CASES = Path("tests/regression/cases.yaml")
DEFAULT_FIXTURES = Path("fixtures/lists")
EVAL_LIST_SEED, EVAL_SEED = 5, 23


def fixture_index(fixtures: Path = DEFAULT_FIXTURES) -> WatchlistIndex:
    with tempfile.TemporaryDirectory() as d:
        store = ListStore(d)
        refresh_list(
            store,
            connector_for("json", "FIXTURE_SANCTIONS", ListType.SANCTIONS),
            str(fixtures / "fixture_sanctions.json"),
        )
        refresh_list(
            store,
            connector_for("json", "FIXTURE_PEP", ListType.PEP),
            str(fixtures / "fixture_pep.json"),
        )
        refresh_list(
            store,
            connector_for("csv", "FIXTURE_INTERNAL", ListType.INTERNAL),
            str(fixtures / "fixture_internal.csv"),
        )
        return WatchlistIndex([s for lid in store.list_ids() if (s := store.current(lid))])


def regression_message(case: dict[str, Any]) -> tuple[str, Any]:
    """(format, payload) for a frozen regression case: "MT"/"MX" text or an EntityRequest."""
    v = str(case["value"])
    builders = {
        "mt103_59": lambda: mt103(beneficiary=PartySpec(name=v)),
        "mt103_50k": lambda: mt103(ordering=PartySpec(name=v)),
        "mt103_59_raw": lambda: mt103(raw_beneficiary=v),
        "mt103_70": lambda: mt103(remittance=v),
        "mt103_72": lambda: mt103(field72=v),
        "mt202_58a": lambda: mt202(beneficiary_institution=v),
        "mt202_56a": lambda: mt202(intermediary=v),
        "mt202cov_b59": lambda: mt202cov(
            ordering=PartySpec(name="HARBOUR SUPPLIES"), beneficiary=PartySpec(name=v)
        ),
        "pacs008_cdtr": lambda: pacs008(creditor=PartySpec(name=v)),
        "pacs008_ultmtcdtr": lambda: pacs008(ultimate_creditor=PartySpec(name=v)),
        "pacs008_ustrd": lambda: pacs008(remittance=v),
        "pacs009_cov_cdtr": lambda: pacs009(cov_creditor=PartySpec(name=v)),
    }
    carrier = case["carrier"]
    if carrier in builders:
        msg = builders[carrier]()
        return ("MX" if msg.lstrip().startswith("<") else "MT"), msg
    if carrier == "entity":
        return "ENTITY", EntityRequest(name=v)
    if carrier in {"entity_passport", "entity_lei"}:
        id_type = "PASSPORT" if carrier == "entity_passport" else "LEI"
        return "ENTITY", EntityRequest(
            name="Unrelated Name", identifiers=[{"type": id_type, "value": v}]
        )
    raise ValueError(f"unknown carrier {carrier}")


def load_regression_cases(cases_file: Path = DEFAULT_CASES) -> list[dict[str, Any]]:
    cases_: list[dict[str, Any]] = yaml.safe_load(cases_file.read_text(encoding="utf-8"))["cases"]
    return cases_


def _regression_case(index: WatchlistIndex, case: dict[str, Any]) -> Case:
    fmt, payload = regression_message(case)
    group = f"{case['id']}|{case['scenario']}"
    target = str(case["expect_entry"])
    if fmt == "ENTITY":
        return _entity(index, payload, group=group, target=target)
    return _message(index, payload, mx=fmt == "MX", group=group, target=target)


def regression_recall(service: Any, tenant: Any, cases_: list[dict[str, Any]]) -> dict[str, Any]:
    """Frozen-suite recall for a tenant config: a case passes when the expected entry is hit and
    the decision is at least ``min_decision`` (the same rule as tests/regression)."""
    from swift_screening.decision.models import Decision

    missed: list[str] = []
    for case in cases_:
        fmt, payload = regression_message(case)
        if fmt == "ENTITY":
            r = service.screen_entity(payload, tenant)
        elif fmt == "MX":
            r = service.screen_mx(payload, tenant)
        else:
            r = service.screen_mt(payload, tenant)
        hit = any(h.matched_entry.id == case["expect_entry"] for h in r.hits)
        if not hit or r.decision.severity < Decision(case["min_decision"]).severity:
            missed.append(str(case["id"]))
    n = len(cases_)
    return {"cases": n, "missed": missed, "recall": (n - len(missed)) / n if n else 1.0}


@dataclass
class EvalSuite:
    regression: list[Case]
    fixture: list[Case]
    held_out: list[Case]

    @classmethod
    def build(
        cls,
        *,
        cases_file: Path = DEFAULT_CASES,
        fixtures: Path = DEFAULT_FIXTURES,
        fixture_limit: int | None = None,
        synth_size: tuple[int, int] = (80, 40),
        negatives: int = 150,
    ) -> EvalSuite:
        index = fixture_index(fixtures)
        regression = [_regression_case(index, c) for c in load_regression_cases(cases_file)]
        fixture = list(itertools.islice(fixture_cases(index), fixture_limit))
        synth = WatchlistIndex(
            [
                synthetic_watchlist(
                    EVAL_LIST_SEED, individuals=synth_size[0], organisations=synth_size[1]
                )
            ]
        )
        held_out = list(cases(synth, split="eval", seed=EVAL_SEED, negatives=negatives))
        return cls(regression, fixture, held_out)


_SUITES: dict[tuple[Any, ...], EvalSuite] = {}


def suite(
    *,
    cases_file: Path = DEFAULT_CASES,
    fixtures: Path = DEFAULT_FIXTURES,
    quick: bool = False,
) -> EvalSuite:
    """The cached gate suite. ``quick`` = a smaller benchmark (for demos and tests); release
    gates use the full one."""
    key = (str(cases_file), str(fixtures), quick)
    if key not in _SUITES:
        kw: dict[str, Any] = (
            {"fixture_limit": 300, "synth_size": (16, 8), "negatives": 40} if quick else {}
        )
        _SUITES[key] = EvalSuite.build(cases_file=cases_file, fixtures=fixtures, **kw)
    return _SUITES[key]


@dataclass
class ModelEval:
    version: str
    suppress_below: float
    regression_positives: int
    regression_lost: list[str]
    fixture_positives: int
    fixture_lost: list[str]
    bench_positives: int
    bench_lost: int
    fp_alerts: int
    fp_suppressed: int

    @property
    def bench_recall(self) -> float:
        return 1.0 - self.bench_lost / self.bench_positives if self.bench_positives else 1.0

    @property
    def fp_reduction(self) -> float:
        return self.fp_suppressed / self.fp_alerts if self.fp_alerts else 0.0

    @property
    def regression_ok(self) -> bool:
        return not self.regression_lost and not self.fixture_lost

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["bench_recall"] = round(self.bench_recall, 6)
        d["fp_reduction"] = round(self.fp_reduction, 6)
        d["regression_ok"] = self.regression_ok
        return d


def evaluate(scorer: Any, s: EvalSuite, suppress_below: float = 0.25) -> ModelEval:
    reg = shadow_evaluate(scorer, s.regression, suppress_below)
    fix = shadow_evaluate(scorer, s.fixture, suppress_below)
    held = shadow_evaluate(scorer, s.held_out, suppress_below)
    return ModelEval(
        version=str(scorer.version),
        suppress_below=suppress_below,
        regression_positives=reg.positives,
        regression_lost=sorted(reg.lost),
        fixture_positives=fix.positives,
        fixture_lost=sorted(fix.lost),
        bench_positives=held.positives,
        bench_lost=held.positives_lost,
        fp_alerts=held.fp_alerts,
        fp_suppressed=held.fp_alerts_suppressed,
    )


@dataclass
class Comparison:
    champion: ModelEval | None
    challenger: ModelEval
    gates: dict[str, bool] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)

    @property
    def eligible(self) -> bool:
        return all(self.gates.values())

    def as_dict(self) -> dict[str, Any]:
        return {
            "champion": self.champion.as_dict() if self.champion else None,
            "challenger": self.challenger.as_dict(),
            "gates": self.gates,
            "eligible_pending_signoff": self.eligible,
            "reasons": self.reasons,
        }


def compare(champion: ModelEval | None, challenger: ModelEval) -> Comparison:
    c = Comparison(champion, challenger)
    c.gates["regression_recall_100"] = challenger.regression_ok
    if not challenger.regression_ok:
        lost = challenger.regression_lost + challenger.fixture_lost
        c.reasons.append(f"would suppress {len(lost)} must-hit case(s): {lost[:10]}")
    base = champion.bench_recall if champion else 0.0
    c.gates["benchmark_recall_ge_champion"] = challenger.bench_recall >= base
    if challenger.bench_recall < base:
        c.reasons.append(f"benchmark recall {challenger.bench_recall:.4f} < champion {base:.4f}")
    return c
