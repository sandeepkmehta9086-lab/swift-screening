"""Phase 3 HTTP API: ops status / alerts / drift, DLQ + replay, result replay, governance queue,
model registry, signed config versions + approvals, and live config reload through build_app."""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from swift_screening.api.app import create_app
from swift_screening.cases.service import CaseService
from swift_screening.config.models import AppConfig, DlqSettings, GovernanceSettings
from swift_screening.health.faults import FAULTS
from swift_screening.lists.store import ListStore
from swift_screening.service import ScreeningService
from swift_screening.storage.db import Database
from swift_screening.synth.generator import PartySpec, mt103
from tests.conftest import CONFIG, TEST_KEY, make_config

ROOT = Path(__file__).resolve().parents[2]
H = {"X-API-Key": TEST_KEY}
MT = {**H, "Content-Type": "text/plain"}
JSON = {**H, "Content-Type": "application/json"}
MALFORMED = "{1:F01BANKGB2LAXXX0000000000}{4:\n:20:\n:59:/X\nNO STRUCTURE\n"


@pytest.fixture
def p3(store: ListStore, db: Database) -> Iterator[tuple[TestClient, ScreeningService, AppConfig]]:
    cfg = make_config(
        dlq=DlqSettings(alert_after=2),
        governance=GovernanceSettings(compliance_approvers=["cco-1"], min_support=3),
    )
    svc = ScreeningService(store, cfg, db)
    with TestClient(create_app(svc, cfg)) as c:
        yield c, svc, cfg
    c.app.state.batch.shutdown(wait=True)  # type: ignore[attr-defined]


def test_ops_status_reports_dependencies_and_breakers(
    p3: tuple[TestClient, ScreeningService, AppConfig],
) -> None:
    c, _, _ = p3
    body = c.get("/v1/ops/status", headers=H).json()
    assert body["status"] == "ok"
    assert body["dependencies"]["database"] == "ok" and body["dependencies"]["lists"] == "ok"
    assert {b["name"] for b in body["breakers"]} >= {"llm"}
    assert body["dlq_open"] == 0 and body["faults_active"] == []
    FAULTS.inject("index", RuntimeError("down"))
    for i in range(3):
        c.post("/v1/screen/mt", content=mt103(seed=900 + i).encode(), headers=MT)
    body = c.get("/v1/ops/status", headers=H).json()
    assert body["status"] == "critical" and body["dependencies"]["index"] == "open"
    assert c.get("/readyz").json()["breakers"]["index"] == "open"
    kinds = [a["kind"] for a in c.get("/v1/ops/alerts", headers=H).json()]
    assert "INDEX_UNAVAILABLE" in kinds
    only = c.get("/v1/ops/alerts", params={"kind": "INDEX_UNAVAILABLE"}, headers=H).json()
    assert only and all(a["kind"] == "INDEX_UNAVAILABLE" for a in only)
    assert c.get("/v1/ops/status").status_code == 401


def test_dlq_list_and_replay_over_http(p3: tuple[TestClient, ScreeningService, AppConfig]) -> None:
    c, _, _ = p3
    for _ in range(2):
        r = c.post("/v1/screen/mt", content=MALFORMED.encode(), headers=MT).json()
        assert r["decision"] == "REVIEW" and "PARSE_FAILED" in r["reason_codes"]
    [entry] = c.get("/v1/dlq", headers=H).json()
    assert entry["attempts"] == 2 and entry["alerted"] and entry["has_body"]
    assert "body" not in entry  # the payment text is never returned
    out = c.post(f"/v1/dlq/{entry['dlq_id']}/replay", headers=H).json()
    assert out["dlq"]["status"] == "open" and out["result"]["decision"] != "PASS"
    assert c.post("/v1/dlq/dlq_unknown/replay", headers=H).status_code == 404
    assert c.get("/v1/dlq", params={"status": "all"}, headers=H).json()
    assert c.get("/v1/ops/status", headers=H).json()["dlq_open"] == 1


def test_result_replay_over_http(p3: tuple[TestClient, ScreeningService, AppConfig]) -> None:
    c, _, _ = p3
    msg = mt103(beneficiary=PartySpec(name="VLADIMIR SERGEYEVICH KORNILOV"), seed=3)
    r = c.post("/v1/screen/mt", content=msg.encode(), headers=MT).json()
    out = c.post(f"/v1/results/{r['screening_id']}/replay", content=msg.encode(), headers=MT)
    assert out.status_code == 200
    body = out.json()
    assert body["same_decision"] and body["replayed"]["decision"] == "BLOCK"
    assert body["version_differences"] == [] and body["list_versions"] == r["list_versions"]
    bad = c.post(f"/v1/results/{r['screening_id']}/replay", content=b"other", headers=MT)
    assert bad.status_code == 422
    assert c.post("/v1/results/scr_nope/replay", content=b"x", headers=MT).status_code == 404
    wrong_type = c.post(
        f"/v1/results/{r['screening_id']}/replay", content=msg.encode(), headers=JSON
    )
    assert wrong_type.status_code == 415


def test_governance_queue_over_http(
    p3: tuple[TestClient, ScreeningService, AppConfig], db: Database
) -> None:
    c, svc, cfg = p3
    t = cfg.tenant("t1")
    assert t is not None
    cs = CaseService(db, svc.get_result)
    for i in range(3):
        r = c.post(
            "/v1/screen/mt",
            content=mt103(beneficiary=PartySpec(name="VLADIMIR KORNILOV"), seed=8100 + i).encode(),
            headers=MT,
        ).json()
        cs.feedback(
            t,
            r["screening_id"],
            label="false_positive",
            reason="namesake",
            analyst_id="a1",
            hit_ids=None,
        )
    created = c.post("/v1/governance/rule-mining/run", headers=H).json()
    assert len(created) == 1 and "sensitivity_lowering" in created[0]["labels"]
    pid = created[0]["proposal_id"]
    eff = created[0]["effect"]
    assert eff["before"]["regression_recall"] == 1.0  # expected effect is attached
    assert c.get("/v1/governance/proposals", params={"status": "pending"}, headers=H).json()
    assert c.get(f"/v1/governance/proposals/{pid}", headers=H).json()["status"] == "pending"
    deny = c.post(
        f"/v1/governance/proposals/{pid}/review",
        json={"reviewer_id": "team-lead", "approve": True, "reason": "looks fine"},
        headers=H,
    )
    assert deny.status_code == 403
    assert (
        c.post(
            f"/v1/governance/proposals/{pid}/apply", json={"applied_by": "ops"}, headers=H
        ).status_code
        == 409
    )
    ok = c.post(
        f"/v1/governance/proposals/{pid}/review",
        json={"reviewer_id": "cco-1", "approve": True, "reason": "confirmed FP pattern"},
        headers=H,
    )
    assert ok.status_code == 200 and ok.json()["status"] == "approved"
    applied = c.post(
        f"/v1/governance/proposals/{pid}/apply", json={"applied_by": "ops"}, headers=H
    ).json()
    assert applied["proposal"]["status"] == "applied" and applied["config_version"].startswith(
        "cfg-"
    )
    assert c.post("/v1/governance/parser-agent/run", headers=H).json() == []
    assert c.get("/v1/governance/proposals/prp_nope", headers=H).status_code == 404


def test_models_and_config_endpoints(p3: tuple[TestClient, ScreeningService, AppConfig]) -> None:
    c, _, cfg = p3
    assert c.get("/v1/models", headers=H).json() == {"scorer": None, "prompt": None}
    versions = c.get("/v1/config/versions", headers=H).json()
    assert versions["active"] == cfg.tenants[0].config_version
    denied = c.post(
        "/v1/config/approvals",
        json={"config_version": "cfg-123456789abc", "approver_id": "intern", "reason": "pls"},
        headers=H,
    )
    assert denied.status_code == 403
    ok = c.post(
        "/v1/config/approvals",
        json={"config_version": "cfg-123456789abc", "approver_id": "cco-1", "reason": "reviewed"},
        headers=H,
    )
    assert ok.status_code == 201 and ok.json()["approver_id"] == "cco-1"


def test_drift_endpoint(p3: tuple[TestClient, ScreeningService, AppConfig]) -> None:
    c, _, _ = p3
    c.post("/v1/screen/mt", content=mt103(seed=1).encode(), headers=MT)
    rep = c.get("/v1/ops/drift", params={"window_hours": 1, "baseline_hours": 24}, headers=H).json()
    assert rep["tenant_id"] == "t1" and any(
        s["segment"].startswith("corridor:") for s in rep["segments"]
    )
    assert rep["drifting"] == []  # not enough volume to judge


# ---------------------------------------------------------------------------- build_app path
def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cfg_text: str) -> Path:
    path = tmp_path / "tenants.yaml"
    path.write_text(cfg_text, encoding="utf-8")
    monkeypatch.chdir(ROOT)
    for k, v in {
        "CONFIG": str(path),
        "DATABASE_URL": f"sqlite:///{tmp_path / 'app.db'}",
        "LIST_STORE": str(tmp_path / "lists"),
        "LOG_JSON": "false",
        "REGISTRY_DIR": str(tmp_path / "registry"),
        "CONFIG_RELOAD_SECONDS": "0.2",
        "LIST_REFRESH_MINUTES": "0",
    }.items():
        monkeypatch.setenv(f"SWIFT_SCREENING_{k}", v)
    return path


def _with_threshold(text: str, review: float) -> str:
    raw = yaml.safe_load(text)
    raw["defaults"]["thresholds"]["review"] = review
    return yaml.safe_dump(raw, sort_keys=False)


def _wait(cond: Any, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


@pytest.mark.scenario("L.12")
def test_live_config_reload_respects_sensitivity_and_approvals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from swift_screening.api import main as asgi
    from swift_screening.cli import main
    from swift_screening.settings import Settings

    text = CONFIG.read_text(encoding="utf-8")
    path = _env(tmp_path, monkeypatch, text)
    assert main(["lists", "load-fixtures"]) == 0
    app = asgi.build_app(Settings())
    h = {"X-API-Key": "demo-p3-key-change-me"}
    with TestClient(app) as c:
        manager = app.state.phase3.manager
        p3 = manager.current.tenant("demo-p3")
        start = p3.config_version
        versions = c.get("/v1/config/versions", headers=h).json()
        assert [v["config_version"] for v in versions["versions"]] == [start]
        assert versions["signatures"]["ok"]
        # (1) more sensitive (lower review threshold): applied live, recorded + signed
        time.sleep(0.3)
        path.write_text(_with_threshold(text, 0.80), encoding="utf-8")
        assert _wait(lambda: manager.current.tenant("demo-p3").thresholds.review == 0.80)
        raised = manager.current.tenant("demo-p3").config_version
        assert app.state.config_holder["config"] is manager.current  # API sees the swap
        assert c.get("/v1/ops/status", headers=h).json()["config"]["config_version"] == raised
        # (2) less sensitive without approval: kept the last good config, alert raised
        time.sleep(0.3)
        path.write_text(_with_threshold(text, 0.90), encoding="utf-8")
        assert _wait(lambda: (manager.last_reload or {}).get("reason") == "approval_required")
        assert manager.current.tenant("demo-p3").thresholds.review == 0.80
        kinds = [a["kind"] for a in c.get("/v1/ops/alerts", headers=h).json()]
        assert "CONFIG_APPROVAL_REQUIRED" in kinds
        # (3) compliance approval for exactly that version -> next reload applies it
        target = yaml.safe_load(_with_threshold(text, 0.90))
        from swift_screening.config.models import load_config

        lowered = tmp_path / "lowered.yaml"
        lowered.write_text(yaml.safe_dump(target), encoding="utf-8")
        new_version = load_config(lowered).tenant("demo-p3").config_version  # type: ignore[union-attr]
        appr = c.post(
            "/v1/config/approvals",
            json={
                "config_version": new_version,
                "approver_id": "compliance-officer-1",
                "reason": "FP reduction signed off",
            },
            headers=h,
        )
        assert appr.status_code == 201
        res = manager.reload()
        assert res["reason"] == "approval_required"
        # every tenant inheriting the default needs its own approval (demo-p3 has one now)
        assert {b["tenant_id"] for b in res["blocked"]} == {"demo", "demo-ai", "public"}
        assert manager.current.tenant("demo-p3").thresholds.review == 0.80
        # (4) invalid file: last good config kept
        path.write_text("tenants: [{tenant_id: x, thresholds: {review: 9}}]", encoding="utf-8")
        assert manager.reload()["reason"] == "invalid"
        assert manager.current.tenant("demo-p3").thresholds.review == 0.80
        assert c.get("/v1/ops/status", headers=h).status_code == 200


def test_build_app_runtime_starts_and_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from swift_screening.api import main as asgi
    from swift_screening.cli import main
    from swift_screening.settings import Settings

    _env(tmp_path, monkeypatch, CONFIG.read_text(encoding="utf-8"))
    monkeypatch.setenv("SWIFT_SCREENING_LIST_REFRESH_MINUTES", "60")
    srcs = tmp_path / "sources.yaml"
    srcs.write_text(
        yaml.safe_dump(
            {
                "sources": [
                    {
                        "list_id": "FIXTURE_SANCTIONS",
                        "format": "json",
                        "source": str(ROOT / "fixtures/lists/fixture_sanctions.json"),
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SWIFT_SCREENING_LIST_SOURCES", str(srcs))
    assert main(["lists", "load-fixtures"]) == 0
    app = asgi.build_app(Settings())
    with TestClient(app) as c:
        assert _wait(lambda: app.state.phase3.refresher.last_run is not None)
        run = app.state.phase3.refresher.last_run
        assert run["refreshed"] == [
            {
                "list_id": "FIXTURE_SANCTIONS",
                "status": "ok",
                "version": run["refreshed"][0]["version"],
            }
        ]
        assert c.get("/healthz").status_code == 200
    assert app.state.phase3.refresher._thread is None  # stopped with the app
