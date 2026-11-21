"""Phase 3 units: sensitivity classification, signed config versions, OPA policy engine
(plumbing, fail-closed, parity with the Python engine when an OPA binary is available), list
refresher alerts, and the Phase 3 CLI commands."""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import update

from swift_screening.adapters import PythonPolicyEngine
from swift_screening.config.models import (
    EmbargoCountry,
    GovernanceSettings,
    TenantConfig,
)
from swift_screening.config.versioning import ApprovalError, ConfigManager
from swift_screening.decision.models import Decision
from swift_screening.decision.opa import (
    OpaPolicyEngine,
    outcome_from_opa,
    policy_input,
)
from swift_screening.decision.policy import PolicyContext, evaluate
from swift_screening.decision.reason_codes import ReasonCode
from swift_screening.evolution.sensitivity import classify, overall
from swift_screening.health.alerts import OpsAlerts
from swift_screening.health.freshness import ListRefresher, ListSourceSpec, load_sources
from swift_screening.lists.store import ListStore
from swift_screening.service import ScreeningService
from swift_screening.storage.db import Database
from swift_screening.storage.phase3 import ConfigVersionRow
from swift_screening.synth.generator import PartySpec, mt103
from tests.conftest import CONFIG, FIXTURES, make_config

ROOT = Path(__file__).resolve().parents[2]


def t1(**kw: Any) -> TenantConfig:
    t = make_config(**kw).tenant("t1")
    assert t is not None
    return t


# ---------------------------------------------------------------------------- sensitivity
@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"thresholds": {"review": 0.9, "block": 0.98, "block_min_name_tokens": 3}}, "lowering"),
        ({"thresholds": {"review": 0.8, "block": 0.98, "block_min_name_tokens": 3}}, "raising"),
        ({"pep_action": "BLOCK"}, "raising"),
        ({"identifier_hit_action": "REVIEW"}, "lowering"),
        ({"rate_limit_per_minute": 5}, "neutral"),
        ({"screening_timeout_ms": 9000}, "lowering"),
        ({"governance": GovernanceSettings(compliance_approvers=["me"])}, "lowering"),
    ],
)
def test_sensitivity_direction(change: dict[str, Any], expected: str) -> None:
    old = t1()
    new = old.model_copy(update=change)
    new = TenantConfig.model_validate(new.model_dump(mode="json"))
    assert overall(classify(old, new)) == expected


def test_sensitivity_lists_and_embargo() -> None:
    old = t1()
    lists = old.lists.model_copy(update={"enabled": old.lists.enabled[:1], "stale_action": "flag"})
    new = old.model_copy(update={"lists": lists})
    ch = {c.path: c.direction for c in classify(old, new)}
    assert ch["lists.enabled"] == "lowering" and ch["lists.stale_action"] == "lowering"
    weaker = [
        e.model_copy(update={"action": "REVIEW"}) if e.code == "KP" else e
        for e in old.embargo_countries
    ]
    extra = [*old.embargo_countries, EmbargoCountry(code="ZZ", names=["zedland"])]
    assert (
        overall(classify(old, old.model_copy(update={"embargo_countries": weaker}))) == "lowering"
    )
    assert overall(classify(old, old.model_copy(update={"embargo_countries": extra}))) == "raising"
    dropped = [e for e in old.embargo_countries if e.code != "IR"]
    assert (
        overall(classify(old, old.model_copy(update={"embargo_countries": dropped}))) == "lowering"
    )
    assert classify(None, old) == [] and classify(old, old) == []


# ---------------------------------------------------------------------------- signed config
def test_config_versions_are_signed_and_tamper_evident(db: Database) -> None:
    cfg = make_config(governance=GovernanceSettings(compliance_approvers=["cco"]))
    mgr = ConfigManager(None, cfg, db=db, signing_key="k-secret")
    recorded = mgr.record()
    assert len(recorded) == len(cfg.tenants) and mgr.record() == []  # idempotent
    assert mgr.verify() == {"ok": True, "checked": len(cfg.tenants), "bad": []}
    with db.session() as s:
        s.execute(
            update(ConfigVersionRow)
            .where(ConfigVersionRow.tenant_id == "t1")
            .values(config_json='{"thresholds": {"review": 0.99}}')
        )
    v = mgr.verify()
    assert not v["ok"] and v["bad"] == [f"t1:{cfg.tenants[0].config_version}"]
    other_key = ConfigManager(None, cfg, db=db, signing_key="another")
    assert not other_key.verify()["ok"]
    with pytest.raises(ApprovalError) as e:
        mgr.approve("t1", "cfg-x", "not-listed", "because")
    assert e.value.status == 403
    assert mgr.approve("t1", "cfg-xyz", "cco", "reviewed")["approver_id"] == "cco"
    assert mgr.approved("t1", "cfg-xyz") and not mgr.approved("t1", "cfg-other")
    assert db.verify_chain()[0]


def test_reload_without_file_and_unchanged(tmp_path: Path, db: Database) -> None:
    from swift_screening.config.models import load_config

    assert ConfigManager(None, make_config(), db=db).reload()["reason"] == "no config file"
    p = tmp_path / "t.yaml"
    p.write_text(CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
    mgr = ConfigManager(p, load_config(p), db=db)
    assert mgr.reload()["reason"] == "unchanged"
    assert mgr.check_file() is None  # mtime unchanged


# ---------------------------------------------------------------------------- OPA engine
def _decide(svc: ScreeningService, t: TenantConfig, msg: str) -> tuple[Any, ...]:
    """Run the screening pipeline up to the policy inputs (for parity checks)."""
    r = svc.screen_mx(msg, t) if msg.lstrip().startswith("<") else svc.screen_mt(msg, t)
    return (r.decision, sorted(r.reason_codes), [h.action for h in r.hits])


def test_policy_input_has_no_names(store: ListStore) -> None:
    cfg = make_config()
    t = cfg.tenant("t1")
    assert t is not None
    captured: list[dict[str, Any]] = []

    def opa(req: httpx.Request) -> httpx.Response:
        captured.append(json.loads(req.content)["input"])
        raise httpx.ConnectError("down")

    eng = OpaPolicyEngine(
        "http://opa.test", PythonPolicyEngine(), transport=httpx.MockTransport(opa)
    )
    svc = ScreeningService(store, cfg.model_copy(), policy_engines={"opa": eng})
    t_opa = t.model_copy(update={"policy": t.policy.model_copy(update={"engine": "opa"})})
    svc.screen_mt(mt103(beneficiary=PartySpec(name="VLADIMIR SERGEYEVICH KORNILOV")), t_opa)
    doc = json.dumps(captured[0])
    assert "KORNILOV" not in doc.upper() and captured[0]["hits"][0]["list_type"] == "sanctions"


def test_opa_answer_is_validated_and_used(store: ListStore) -> None:
    cfg = make_config()
    t = cfg.tenant("t1")
    assert t is not None
    t_opa = t.model_copy(update={"policy": t.policy.model_copy(update={"engine": "opa"})})
    answers: list[Any] = [
        {"decision": "BLOCK", "reasons": ["HIT_SANCTIONS"], "hit_actions": [], "geo_actions": []},
        {"decision": "PASS", "reasons": [], "hit_actions": [], "geo_actions": []},  # malformed
        {"decision": "NOPE"},
    ]

    def opa(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"result": answers.pop(0)})

    eng = OpaPolicyEngine(
        "http://opa.test", PythonPolicyEngine(), transport=httpx.MockTransport(opa)
    )
    svc = ScreeningService(store, cfg, policy_engines={"opa": eng})
    r = svc.screen_mt(mt103(seed=1), t_opa)
    assert r.decision == Decision.BLOCK and r.rule_set_version == "rules-rego-1.0"
    for _ in range(2):  # a PASS without NO_MATCH, an unknown decision: never trusted
        r = svc.screen_mt(mt103(seed=2 + _), t_opa)
        assert r.decision == Decision.REVIEW and "POLICY_ENGINE_UNAVAILABLE" in r.reason_codes
    with pytest.raises(ValueError):
        outcome_from_opa(
            {"decision": "REVIEW", "reasons": [], "hit_actions": [], "geo_actions": []}, 0, 0
        )
    with pytest.raises(ValueError):
        outcome_from_opa(
            {"decision": "REVIEW", "reasons": ["X"], "hit_actions": [], "geo_actions": []}, 0, 0
        )


def test_rego_policy_file_mirrors_python_rule_set() -> None:
    from swift_screening.decision.opa import REGO_POLICY

    text = REGO_POLICY.read_text(encoding="utf-8")
    assert "package swift_screening.policy" in text and 'version := "rules-rego-1.0"' in text
    for code in ReasonCode:
        if code.value in {
            "HIT_SANCTIONS",
            "HIT_PEP",
            "HIT_INTERNAL",
            "HIT_IDENTIFIER",
            "TRUNCATION_SUSPECTED",
            "EMBARGO_COUNTRY",
            "EMBARGO_REGION",
            "PARSE_FAILED",
            "LIST_UNAVAILABLE",
            "LIST_STALE",
            "POSSIBLE_DUPLICATE",
            "NO_MATCH",
        }:
            assert f'"{code.value}"' in text, code  # every policy-owned reason is in the Rego


OPA_BIN = shutil.which("opa")


@pytest.mark.skipif(OPA_BIN is None, reason="OPA binary not installed (parity runs in CI with opa)")
def test_opa_parity_with_python_engine_on_corpus_and_regression(store: ListStore) -> None:
    """Agent.md Phase 3 task 7: identical decisions, hit/geo actions and reason sets."""
    from swift_screening.evolution.gates import load_regression_cases, regression_message

    assert OPA_BIN is not None
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen(
        [
            OPA_BIN,
            "run",
            "--server",
            f"--addr=127.0.0.1:{port}",
            str(ROOT / "src/swift_screening/decision/rego"),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(100):
            try:
                httpx.get(f"http://127.0.0.1:{port}/health", timeout=0.2)
                break
            except httpx.HTTPError:
                time.sleep(0.1)
        cfg = make_config()
        t = cfg.tenant("t1")
        assert t is not None
        t_opa = t.model_copy(update={"policy": t.policy.model_copy(update={"engine": "opa"})})
        eng = OpaPolicyEngine(f"http://127.0.0.1:{port}", PythonPolicyEngine(), timeout_s=2.0)
        py = ScreeningService(store, cfg)
        rego = ScreeningService(store, cfg, policy_engines={"opa": eng})
        corpus = [
            p.read_text(encoding="utf-8")
            for p in sorted((ROOT / "tests/corpus").rglob("*.*"))
            if p.suffix in {".txt", ".xml", ".fin"}
        ]
        messages = corpus + [
            m
            for c in load_regression_cases(ROOT / "tests/regression/cases.yaml")
            for f, m in [regression_message(c)]
            if f != "ENTITY"
        ]
        assert len(messages) > 50
        for msg in messages:
            assert _decide(py, t, msg) == _decide(rego, t_opa, msg), msg[:80]
        assert eng.breaker.state == "closed"
    finally:
        proc.terminate()


def test_python_engine_reference_outcomes_for_parity_inputs() -> None:
    """The decision table the Rego must reproduce, on synthetic policy inputs."""
    t = t1()
    out = evaluate([], [], [], PolicyContext(), t)
    assert out.decision == Decision.PASS and out.reasons == [ReasonCode.NO_MATCH]
    out = evaluate([], [], [], PolicyContext(stale_lists=["X"]), t)
    assert out.decision == Decision.REVIEW and ReasonCode.LIST_STALE in out.reasons
    out = evaluate([], [], [], PolicyContext(flags=[ReasonCode.SEMANTIC_UNAVAILABLE]), t)
    assert out.decision == Decision.PASS and out.reasons[0] == ReasonCode.NO_MATCH
    doc = policy_input([], [], [], PolicyContext(forced_reasons=[ReasonCode.TIMEOUT]), t)
    assert doc["context"]["forced_reasons"] == ["TIMEOUT"] and doc["tenant"]["review"] == 0.82


# ---------------------------------------------------------------------------- refresher
def test_refresher_alerts_on_failure_shrink_and_sla(tmp_path: Path) -> None:
    store = ListStore(tmp_path / "lists")
    alerts = OpsAlerts()
    big = tmp_path / "big.json"
    small = tmp_path / "small.json"
    data = json.loads((FIXTURES / "fixture_sanctions.json").read_text(encoding="utf-8"))
    big.write_text(json.dumps(data), encoding="utf-8")
    entries_key = "entries" if isinstance(data, dict) and "entries" in data else None
    if entries_key:
        small_data = {**data, "entries": data["entries"][:3]}
    else:
        small_data = data[:3]
    small.write_text(json.dumps(small_data), encoding="utf-8")
    spec = ListSourceSpec(list_id="FIXTURE_SANCTIONS", format="json", source=str(big))
    cfg = make_config()
    r = ListRefresher(store, [spec], alerts, lambda: cfg, retries=1, backoff_seconds=0)
    out = r.run_once()
    assert out["refreshed"][0]["status"] == "ok"
    r.sources = [spec.model_copy(update={"source": str(small)})]
    assert r.refresh()[0]["status"] == "rejected"
    assert alerts.recent(kind="LIST_SHRINK_REJECTED")
    r.sources = [spec.model_copy(update={"source": str(tmp_path / "missing.json")})]
    assert r.refresh()[0]["status"] == "failed"
    assert alerts.recent(kind="LIST_REFRESH_FAILED")
    from datetime import UTC, datetime, timedelta

    statuses = r.check_sla(now=datetime.now(UTC) + timedelta(days=5))
    assert statuses[0]["stale"] and alerts.recent(kind="LIST_SLA_BREACH")


def test_load_sources_validates(tmp_path: Path) -> None:
    p = tmp_path / "s.yaml"
    p.write_text("sources:\n  - {list_id: X, format: nope}\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_sources(p)
    p.write_text("sources:\n  - {list_id: OFAC_SDN, format: ofac}\n", encoding="utf-8")
    assert load_sources(p)[0].source is None


# ---------------------------------------------------------------------------- CLI
def json_tail(out: str) -> Any:
    """The JSON document a CLI command printed (log lines may come before it)."""
    start = 0 if out.lstrip().startswith(("{", "[")) else out.index("\n{") + 1
    return json.loads(out[start:])


@pytest.fixture
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(ROOT)
    for k, v in {
        "CONFIG": str(CONFIG),
        "DATABASE_URL": f"sqlite:///{tmp_path / 'cli.db'}",
        "LIST_STORE": str(tmp_path / "lists"),
        "LOG_JSON": "false",
        "REGISTRY_DIR": str(tmp_path / "registry"),
    }.items():
        monkeypatch.setenv(f"SWIFT_SCREENING_{k}", v)
    return tmp_path


def test_cli_list_shrink_approval_flow(cli_env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from swift_screening.cli import main

    assert main(["lists", "load-fixtures"]) == 0
    small = cli_env / "small.json"
    data = json.loads((FIXTURES / "fixture_sanctions.json").read_text(encoding="utf-8"))
    small.write_text(
        json.dumps(
            {**data, "entries": data["entries"][:3]} if isinstance(data, dict) else data[:3]
        ),
        encoding="utf-8",
    )
    load = [
        "lists",
        "load",
        "--format",
        "json",
        "--list-id",
        "FIXTURE_SANCTIONS",
        "--source",
        str(small),
    ]
    assert main(load) == 3  # rejected by the shrink guard
    capsys.readouterr()
    assert main(["lists", "pending"]) == 0
    pending = json.loads(capsys.readouterr().out)
    assert pending[0]["list_id"] == "FIXTURE_SANCTIONS" and pending[0]["pending_entries"] == 3
    deny = [
        "lists",
        "approve",
        "--list-id",
        "FIXTURE_SANCTIONS",
        "--approver",
        "intern",
        "--reason",
        "ok",
    ]
    assert main(deny) == 3
    ok = [
        "lists",
        "approve",
        "--list-id",
        "FIXTURE_SANCTIONS",
        "--approver",
        "compliance-officer-1",
        "--reason",
        "source really shrank",
    ]
    assert main(ok) == 0
    assert main(["lists", "approve", *ok[2:]]) == 2  # nothing pending any more


def test_cli_dlq_replay_and_config(cli_env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from swift_screening.cli import main

    assert main(["lists", "load-fixtures"]) == 0
    bad = cli_env / "bad.txt"
    bad.write_text("{1:F01BANKGB2LAXXX0000000000}{4:\n:20:\n", encoding="utf-8")
    assert main(["screen", str(bad)]) == 10  # REVIEW (fail closed)
    capsys.readouterr()
    assert main(["dlq", "list"]) == 0
    listing = capsys.readouterr().out
    [entry] = json.loads(listing[listing.index("[") :])
    assert entry["reason"] == "PARSE_FAILED"
    assert main(["dlq", "replay", entry["dlq_id"]]) == 1  # still failing: stays queued
    assert main(["dlq", "purge", "--days", "30"]) == 0
    good = cli_env / "good.txt"
    good.write_text(mt103(seed=12), encoding="utf-8")
    capsys.readouterr()
    assert main(["screen", str(good)]) == 0
    out = capsys.readouterr().out  # may be preceded by log lines
    sid = json_tail(out)["screening_id"]
    assert main(["replay", sid, str(good)]) == 0
    assert main(["config", "record"]) == 0 and main(["config", "verify"]) == 0
    assert main(["config", "diff", str(CONFIG)]) == 0
    assert main(["ops", "alerts"]) == 0
    assert main(["drift", "--tenant", "demo"]) == 0


def test_cli_models_status_and_rollback_refusal(
    cli_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from swift_screening.cli import main

    assert main(["models", "status"]) == 0
    out = capsys.readouterr().out
    st = json_tail(out)
    assert st["scorer"]["champion"] == "precision-scorer-v1"
    assert main(["models", "rollback", "--by", "ops", "--reason", "test"]) == 3  # nothing before


# ---------------------------------------------------------------------------- CI change gate
def test_change_gate_classifies_change_types() -> None:
    import sys

    sys.path.insert(0, str(ROOT / "tools"))
    import change_gate

    types = change_gate.classify(
        [
            "src/swift_screening/matching/models/precision-scorer-v2.json",
            "src/swift_screening/llm/prompts/extract_entities.v2.txt",
            "src/swift_screening/decision/rego/policy.rego",
            "src/swift_screening/decision/policy.py",
            "config/tenants.example.yaml",
            "tests/regression/cases.yaml",
            "src/swift_screening/service.py",
            "README.md",
        ]
    )
    assert set(types) == {"models", "prompts", "rules", "config", "regression", "code", "docs"}
    assert len(types["rules"]) == 2
    # a prompt without an approval record is blocked
    assert change_gate.prompt_gate(["src/swift_screening/llm/prompts/x.v9.txt"])
