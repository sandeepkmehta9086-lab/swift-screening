"""Phase 3 evolution and governance (Agent.md section 5.M).

Exit gates covered here:
* "Promotion pipeline refuses a challenger with a seeded recall regression" (M.2);
* "A sensitivity-lowering proposal can't be applied without the compliance approval record" (M.5).
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import update

from swift_screening.config.models import (
    AppConfig,
    DlqSettings,
    DriftSettings,
    GovernanceSettings,
    TenantConfig,
)
from swift_screening.evolution import gates
from swift_screening.evolution.drift import drift_report, js_distance, psi
from swift_screening.evolution.governance import Governance, GovernanceError, mask
from swift_screening.evolution.registry import (
    ModelRegistry,
    RegistryError,
    compare_scorers,
    nightly,
)
from swift_screening.health.alerts import OpsAlerts
from swift_screening.lists.store import ListStore
from swift_screening.matching.scorer import DEFAULT_MODEL
from swift_screening.service import ScreeningService
from swift_screening.storage.db import Database, ResultRow
from swift_screening.storage.phase3 import Phase3Store
from swift_screening.synth.generator import PartySpec, mt103
from tests.conftest import make_config

ROOT = Path(__file__).resolve().parents[2]
APPROVERS = ["cco-1", "cco-2"]


def variant(bias_shift: float, version: str) -> str:
    """The shipped model with a shifted intercept: +x scores everything higher (fewer
    suppressions = worse precision), a large -x scores everything ~0 (suppresses must-hits)."""
    d = json.loads(DEFAULT_MODEL.read_text(encoding="utf-8"))
    d["bias"] = d["bias"] + bias_shift
    d["version"] = version
    return json.dumps(d)


@pytest.fixture(scope="module")
def suite() -> gates.EvalSuite:
    return gates.suite(
        cases_file=ROOT / "tests" / "regression" / "cases.yaml",
        fixtures=ROOT / "fixtures" / "lists",
        quick=True,
    )


@pytest.fixture
def registry(tmp_path: Path, db: Database) -> ModelRegistry:
    reg = ModelRegistry(tmp_path / "registry", db=db, approvers=lambda: APPROVERS)
    reg.ensure_seeded()
    return reg


# ---------------------------------------------------------------------------- M.1 / M.2
@pytest.mark.scenario("M.1")
def test_better_precision_same_recall_is_eligible_after_signoff(
    registry: ModelRegistry, suite: gates.EvalSuite, db: Database
) -> None:
    shipped = registry.state("scorer")["champion"]
    # A lenient champion (worse precision) is in place; the shipped model challenges it.
    registry.register("scorer", "lenient-v0", variant(+4.0, "lenient-v0"), by="ds-team")
    registry.state("scorer")
    st = registry.state("scorer")
    st["champion"], st["previous"] = "lenient-v0", [shipped]
    registry._save("scorer", st)
    report_id, report = compare_scorers(registry, shipped, suite=suite)
    champ, chal = report["champion"], report["challenger"]
    assert chal["fp_reduction"] > champ["fp_reduction"]  # better precision ...
    assert chal["bench_recall"] >= champ["bench_recall"]  # ... same recall
    assert report["gates"] == {"regression_recall_100": True, "benchmark_recall_ge_champion": True}
    assert report["eligible_pending_signoff"]
    # eligible is not promoted: sign-off rules
    with pytest.raises(RegistryError, match="not an authorised"):
        registry.promote("scorer", shipped, report_id=report_id, approver_id="intern", reason="ok")
    with pytest.raises(RegistryError, match="reason"):
        registry.promote("scorer", shipped, report_id=report_id, approver_id="cco-1", reason="")
    assert registry.state("scorer")["champion"] == "lenient-v0"
    st = registry.promote(
        "scorer", shipped, report_id=report_id, approver_id="cco-1", reason="precision +, recall ="
    )
    assert st["champion"] == shipped and st["previous"][-1] == "lenient-v0"
    events = [h["event"] for h in st["history"]]
    assert events.count("promotion_refused") == 2 and events[-1] == "promoted"
    audit = Phase3Store(db).audit_events(tenant_id="_registry", event_type="model_promoted")
    assert audit and audit[-1]["payload"]["by"] == "cco-1"
    # one-command rollback
    st = registry.rollback("scorer", by="ops", reason="incident 42")
    assert st["champion"] == "lenient-v0"


@pytest.mark.scenario("M.2")
def test_challenger_losing_a_regression_hit_is_refused(
    registry: ModelRegistry, suite: gates.EvalSuite
) -> None:
    registry.register("scorer", "harsh-v9", variant(-25.0, "harsh-v9"), by="ds-team")
    report_id, report = compare_scorers(registry, "harsh-v9", suite=suite)
    assert report["gates"]["regression_recall_100"] is False
    assert report["challenger"]["regression_lost"]  # names the lost frozen cases
    assert not report["eligible_pending_signoff"]
    champion = registry.state("scorer")["champion"]
    with pytest.raises(RegistryError, match="gates failed"):
        registry.promote(
            "scorer", "harsh-v9", report_id=report_id, approver_id="cco-1", reason="please"
        )
    assert registry.state("scorer")["champion"] == champion


def test_report_must_match_the_exact_artifact(
    registry: ModelRegistry, suite: gates.EvalSuite
) -> None:
    shipped = registry.state("scorer")["champion"]
    registry.register("scorer", "good-v2", variant(0.0, "good-v2"), by="ds-team")
    report_id, _ = compare_scorers(registry, "good-v2", suite=suite)
    registry.register("scorer", "other-v3", variant(0.1, "other-v3"), by="ds-team")
    with pytest.raises(RegistryError, match="different artifact"):
        registry.promote(
            "scorer", "other-v3", report_id=report_id, approver_id="cco-1", reason="x y z"
        )
    with pytest.raises(RegistryError, match="four-eyes"):
        registry.promote(
            "scorer", "good-v2", report_id=report_id, approver_id="ds-team", reason="mine"
        )
    assert registry.state("scorer")["champion"] == shipped
    with pytest.raises(RegistryError, match="other content"):
        registry.register("scorer", "good-v2", variant(0.5, "good-v2"), by="ds-team")


# ---------------------------------------------------------------------------- M.4
@pytest.mark.scenario("M.4")
def test_nightly_failure_rolls_back_to_previous_champion(
    registry: ModelRegistry, suite: gates.EvalSuite
) -> None:
    good = registry.state("scorer")["champion"]
    registry.register("scorer", "drifted-v5", variant(-25.0, "drifted-v5"), by="ds-team")
    st = registry.state("scorer")  # e.g. promoted before a new frozen case was added
    st["previous"], st["champion"] = [good], "drifted-v5"
    registry._save("scorer", st)
    res = nightly(registry, suite=suite)
    assert res["ok"] and res["champion"] == good and res["rolled_back"] == ["drifted-v5"]
    assert registry.state("scorer")["history"][-1]["event"] == "auto_rollback"
    assert registry.alerts.recent(kind="MODEL_AUTO_ROLLBACK")
    assert nightly(registry, suite=suite)["rolled_back"] == []  # healthy: nothing to do


def test_corrupt_registry_artifact_is_a_broken_scorer(registry: ModelRegistry) -> None:
    version = registry.state("scorer")["champion"]
    p = registry.root / "scorer" / "versions" / f"{version}.json"
    data = json.loads(p.read_text(encoding="utf-8"))
    data["artifact"] = data["artifact"].replace('"bias"', '"bias_"')
    p.write_text(json.dumps(data), encoding="utf-8")
    s = registry.champion_scorer()
    with pytest.raises(RuntimeError):
        s.score([], [])
    assert registry.alerts.recent(kind="SCORER_UNAVAILABLE")


# ---------------------------------------------------------------------------- M.8
@pytest.mark.scenario("M.8")
def test_prompt_version_change_needs_gate_and_approval(registry: ModelRegistry) -> None:
    prompt = (ROOT / "src/swift_screening/llm/prompts/extract_entities.v1.txt").read_text(
        encoding="utf-8"
    )
    registry.register("prompt", "extract_entities.v1", prompt, by="bundled")
    st = registry.state("prompt")
    st["champion"] = "extract_entities.v1"
    registry._save("prompt", st)
    registry.register("prompt", "extract_entities.v2", prompt + "\nBe terse.", by="ml-eng")
    failing = registry.save_report(
        "prompt",
        "extract_entities.v2",
        {
            "gates": {"regression_suites_pass": False},
            "eligible_pending_signoff": False,
            "reasons": ["G.1 recall dropped"],
        },
    )
    with pytest.raises(RegistryError, match="gates failed"):
        registry.promote(
            "prompt", "extract_entities.v2", report_id=failing, approver_id="cco-2", reason="go"
        )
    passing = registry.save_report(
        "prompt",
        "extract_entities.v2",
        {
            "gates": {"regression_suites_pass": True},
            "eligible_pending_signoff": True,
            "reasons": [],
        },
    )
    with pytest.raises(RegistryError, match="authorised"):
        registry.promote(
            "prompt", "extract_entities.v2", report_id=passing, approver_id="ml-eng2", reason="go"
        )
    st = registry.promote(
        "prompt",
        "extract_entities.v2",
        report_id=passing,
        approver_id="cco-2",
        reason="ok after G.*",
    )
    assert st["champion"] == "extract_entities.v2" and st["previous"] == ["extract_entities.v1"]


@pytest.mark.scenario("M.8")
def test_cli_gate_prompt_runs_the_gate_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from swift_screening.cli import main

    monkeypatch.chdir(ROOT)
    monkeypatch.setenv("SWIFT_SCREENING_DATABASE_URL", f"sqlite:///{tmp_path / 'g.db'}")
    monkeypatch.setenv("SWIFT_SCREENING_REGISTRY_DIR", str(tmp_path / "reg"))
    monkeypatch.setenv("SWIFT_SCREENING_LIST_STORE", str(tmp_path / "lists"))
    p = tmp_path / "p.txt"
    p.write_text("system\n===USER===\n{text}", encoding="utf-8")
    ok = main(
        [
            "models",
            "gate-prompt",
            str(p),
            "--version",
            "x.v2",
            "--by",
            "dev",
            "--command",
            'python -c "import sys; sys.exit(0)"',
        ]
    )
    bad = main(
        [
            "models",
            "gate-prompt",
            str(p),
            "--version",
            "x.v3",
            "--by",
            "dev",
            "--command",
            'python -c "import sys; sys.exit(3)"',
        ]
    )
    assert (ok, bad) == (0, 1)


# ---------------------------------------------------------------------------- M.3 drift
def _screen_corridor(
    svc: ScreeningService, t: TenantConfig, n: int, alerts: int, tag: str
) -> set[str | None]:
    corridors = set()
    for i in range(n):
        name = "VLADIMIR KORNILOV" if i < alerts else f"Harbour Supplies {tag} {i}"
        r = svc.screen_mt(
            mt103(beneficiary=PartySpec(name=name), seed=(1000 if tag == "base" else 5000) + i),
            t,
        )
        corridors.add(r.corridor)
    return corridors


@pytest.mark.scenario("M.3")
def test_alert_rate_doubling_on_a_corridor_raises_drift_alert(
    store: ListStore, db: Database
) -> None:
    cfg = make_config(drift=DriftSettings(min_volume=10, alert_rate_ratio=2.0))
    t = cfg.tenant("t1")
    assert t is not None
    svc = ScreeningService(store, cfg, db, alerts=OpsAlerts(db))
    [corridor] = _screen_corridor(svc, t, 20, 2, "base")  # 10 % alerts, one corridor
    assert corridor is not None and "->" in corridor  # e.g. "GB->DE" from the agents' BICs
    with db.session() as s:  # move the baseline back in time
        s.execute(update(ResultRow).values(created_at=datetime.now(UTC) - timedelta(days=2)))
    _screen_corridor(svc, t, 20, 8, "cur")  # 40 % alerts on the same corridor
    rep = drift_report(db, t, alerts=svc.alerts)
    seg = next(s for s in rep["segments"] if s["segment"] == f"corridor:{corridor}")
    assert seg["judged"] and seg["alert_rate_ratio"] >= 2.0
    assert "DRIFT_ALERT_RATE" in seg["alerts"] and f"corridor:{corridor}" in rep["drifting"]
    raised = svc.alerts.recent(kind="DRIFT_ALERT_RATE")
    assert any(a["details"]["segment"] == f"corridor:{corridor}" for a in raised)
    quiet = drift_report(db, t.model_copy(update={"drift": DriftSettings(min_volume=50)}))
    assert quiet["drifting"] == []  # too little volume to judge


def test_drift_statistics() -> None:
    same = [0.1, 0.5, 0.9] * 50
    assert psi(same, same) < 0.01
    assert psi([0.1] * 100, [0.99] * 100) > 1.0
    from collections import Counter

    assert js_distance(Counter(a=5), Counter(a=9)) == 0.0
    assert js_distance(Counter(a=5), Counter(b=5)) == pytest.approx(1.0)


# ---------------------------------------------------------------------------- M.5 / M.6 rule mining
def _gov_config() -> AppConfig:
    return make_config(governance=GovernanceSettings(compliance_approvers=APPROVERS, min_support=3))


def _labelled(
    svc: ScreeningService, db: Database, t: TenantConfig, name: str, label: str, n: int
) -> list[str]:
    from swift_screening.cases.service import CaseService

    cs = CaseService(db, svc.get_result)
    ids = []
    for i in range(n):
        r = svc.screen_mt(mt103(beneficiary=PartySpec(name=name), seed=7000 + i + len(label)), t)
        assert r.hits
        cs.feedback(
            t, r.screening_id, label=label, reason="analyst review", analyst_id="a-1", hit_ids=None
        )  # type: ignore[arg-type]
        ids.append(r.screening_id)
    return ids


@pytest.fixture
def gov_env(
    store: ListStore, db: Database, tmp_path: Path
) -> tuple[ScreeningService, Governance, TenantConfig, Path]:
    cfg = _gov_config()
    t = cfg.tenant("t1")
    assert t is not None
    svc = ScreeningService(store, cfg, db)
    path = tmp_path / "tenants.yaml"
    import yaml

    path.write_text(yaml.safe_dump({"tenants": [t.model_dump(mode="json")]}), encoding="utf-8")
    g = Governance(db, lambda: cfg, effect=None, config_path=path)
    return svc, g, t, path


@pytest.mark.scenario("M.5")
def test_threshold_raise_is_sensitivity_lowering_and_blocked_until_compliance(
    gov_env: tuple[ScreeningService, Governance, TenantConfig, Path], db: Database
) -> None:
    svc, g, t, _ = gov_env
    _labelled(svc, db, t, "VLADIMIR KORNILOV", "false_positive", 3)  # REVIEW-level namesake
    [p] = g.run_rule_mining(t.tenant_id)
    assert p["kind"] == "config_patch" and "thresholds.review" in p["patch"]
    assert p["patch"]["thresholds.review"] > t.thresholds.review
    assert p["sensitivity"] == "lowering" and "sensitivity_lowering" in p["labels"]
    assert p["evidence"]["dispositions"] == 3 and p["diff_text"].startswith("# tenant")
    assert g.run_rule_mining(t.tenant_id) == []  # no duplicate while open
    # exit gate: cannot be applied before approval, nor approved by a non-compliance reviewer
    with pytest.raises(GovernanceError, match="approval required"):
        g.apply(t.tenant_id, p["proposal_id"], applied_by="ops")
    with pytest.raises(GovernanceError) as e:
        g.review(
            t.tenant_id, p["proposal_id"], reviewer_id="team-lead", approve=True, reason="fine"
        )
    assert e.value.status == 403
    # a status flag alone is not enough: the approval must be in the audit log
    from swift_screening.storage.phase3 import ProposalRow

    with db.session() as s:
        s.execute(update(ProposalRow).values(status="approved"))
    with pytest.raises(GovernanceError, match="no compliance approval record"):
        g.apply(t.tenant_id, p["proposal_id"], applied_by="ops")
    with db.session() as s:
        s.execute(update(ProposalRow).values(status="pending"))
    g.review(
        t.tenant_id,
        p["proposal_id"],
        reviewer_id="cco-1",
        approve=True,
        reason="FP pattern confirmed",
    )
    out = g.apply(t.tenant_id, p["proposal_id"], applied_by="ops")
    assert out["proposal"]["status"] == "applied"
    assert str(p["patch"]["thresholds.review"]) in (out["patched_config"] or "")
    # the config reload will accept exactly this version (approval record written)
    from swift_screening.config.versioning import ConfigManager

    mgr = ConfigManager(None, AppConfig(tenants=[t]), db=db)
    assert mgr.approved(t.tenant_id, out["config_version"])
    with pytest.raises(GovernanceError):
        g.apply(t.tenant_id, p["proposal_id"], applied_by="ops")  # already applied


@pytest.mark.scenario("M.6")
def test_more_sensitive_rule_takes_the_normal_review_path(
    gov_env: tuple[ScreeningService, Governance, TenantConfig, Path], db: Database
) -> None:
    svc, g, t, _ = gov_env
    _labelled(svc, db, t, "VLADIMIR KORNILOV", "true_match", 3)  # confirmed, but only REVIEW
    [p] = g.run_rule_mining(t.tenant_id)
    assert p["patch"]["thresholds.block"] < t.thresholds.block
    assert p["sensitivity"] == "raising"
    assert "sensitivity_lowering" not in p["labels"] and "normal_review" in p["labels"]
    with pytest.raises(GovernanceError, match="four-eyes"):
        g.review(
            t.tenant_id, p["proposal_id"], reviewer_id=p["created_by"], approve=True, reason="self"
        )
    g.review(
        t.tenant_id,
        p["proposal_id"],
        reviewer_id="team-lead",
        approve=True,
        reason="more blocks ok",
    )
    assert (
        g.apply(t.tenant_id, p["proposal_id"], applied_by="ops")["proposal"]["status"] == "applied"
    )


def test_rule_mining_effect_estimate_shows_regression_impact(
    store: ListStore, db: Database
) -> None:
    from swift_screening.evolution.governance import benchmark_effect

    cfg = _gov_config()
    t = cfg.tenant("t1")
    assert t is not None
    svc = ScreeningService(store, cfg, db)
    _labelled(svc, db, t, "VLADIMIR KORNILOV", "false_positive", 3)
    g = Governance(
        db, lambda: cfg, effect=benchmark_effect(svc, ROOT / "tests/regression/cases.yaml")
    )
    [p] = g.run_rule_mining("t1")
    eff = p["effect"]
    assert eff["before"]["regression_recall"] == 1.0
    assert "after" in eff and "regression_recall_drop" in eff  # reviewers see the cost


# ---------------------------------------------------------------------------- M.7 parser agent
@pytest.mark.scenario("M.7")
def test_parser_agent_proposes_a_pr_never_a_runtime_change(store: ListStore, db: Database) -> None:
    import swift_screening.parsing.mt.parser as mt_parser

    cfg = make_config(dlq=DlqSettings(alert_after=5))
    t = cfg.tenant("t1")
    assert t is not None
    svc = ScreeningService(store, cfg, db)
    src_before = hashlib.sha256(Path(mt_parser.__file__).read_bytes()).hexdigest()
    bad = [
        "{1:F01BANKGB2LAXXX0000000000}{4:\n:20:REF\n:59:/X\nSECRET NAME ONE\n",
        "{1:F01BANKGB2LAXXX0000000000}{4:\n:20:REG\n:59:/Y\nSECRET NAME TWO\n",
    ]
    before = [svc.screen_mt(m, t).reason_codes for m in bad]
    assert all("PARSE_FAILED" in r for r in before)
    g = Governance(db, lambda: cfg)
    [p] = g.run_parser_agent("t1")
    assert p["kind"] == "parser_patch" and "pr_required" in p["labels"]
    assert p["evidence"]["messages"] == 2
    blob = json.dumps(p["evidence"])
    assert "SECRET" not in blob and "NAME" not in blob  # masked samples only
    assert "def test_cluster_is_parsed" in p["evidence"]["test_skeleton"]
    g.review("t1", p["proposal_id"], reviewer_id="team-lead", approve=True, reason="needs fixing")
    with pytest.raises(GovernanceError, match="never applied at runtime"):
        g.apply("t1", p["proposal_id"], applied_by="ops")
    assert hashlib.sha256(Path(mt_parser.__file__).read_bytes()).hexdigest() == src_before
    svc2 = ScreeningService(store, cfg)
    assert [svc2.screen_mt(m, t).reason_codes for m in bad] == before  # behaviour unchanged


def test_mask_keeps_structure_drops_content() -> None:
    m = mask("{1:F01BANKGB2LAXXX0000000000}{4:\n:20:REF123\n:59:/DE89\nJOHN DOE\n-}")
    assert ":20:" in m and ":59:" in m and "JOHN" not in m and "{4:" in m
    x = mask('<Document xmlns="urn:x"><Nm Ccy="EUR">John 12</Nm></Document>')
    assert "<Nm" in x and "John" not in x and 'xmlns="urn:x"' in x


def _unused(*_: Any) -> None:  # keep imports referenced for readers of the fixtures above
    _ = (Database,)
