"""Phase 2 REST API: pair screening, batch + signed webhooks (K.*), case management and
four-eyes (J.*), feedback, explanations, AI status, UI."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from swift_screening.api.app import create_app
from swift_screening.batch import verify_signature
from swift_screening.batch.processor import SIGNATURE_HEADER
from swift_screening.config.models import AppConfig
from swift_screening.lists.store import ListStore
from swift_screening.llm.providers import LocalHeuristicProvider, ScriptedLLMProvider
from swift_screening.service import ScreeningService
from swift_screening.storage.db import Database
from swift_screening.synth.generator import PartySpec, mt103, pacs008
from tests.conftest import AI_KEY, AI_OTHER_KEY, TEST_KEY, WEBHOOK_SECRET, auth

JSON = {"Content-Type": "application/json"}


def H(key: str = AI_KEY) -> dict[str, str]:
    return {**auth(key), **JSON}


@pytest.fixture
def ai_service(store: ListStore, ai_config: AppConfig, db: Database) -> ScreeningService:
    return ScreeningService(store, ai_config, db, llm=LocalHeuristicProvider())


@pytest.fixture
def ai_client(ai_service: ScreeningService, ai_config: AppConfig) -> Iterator[TestClient]:
    with TestClient(create_app(ai_service, ai_config)) as c:
        yield c
    c.app.state.batch.shutdown(wait=True)  # type: ignore[attr-defined]


def screen_mt(client: TestClient, msg: str, key: str = AI_KEY) -> dict[str, Any]:
    r = client.post(
        "/v1/screen/mt", content=msg.encode(), headers={**auth(key), "Content-Type": "text/plain"}
    )
    assert r.status_code == 200, r.text
    return r.json()


def alert_for(client: TestClient, screening_id: str, key: str = AI_KEY) -> dict[str, Any]:
    rows = client.get("/v1/alerts?status=all&limit=500", headers=auth(key)).json()
    return next(a for a in rows if a["screening_id"] == screening_id)


BLOCK_MSG = mt103(beneficiary=PartySpec(name="KIM CHOL SONG"), seed=31)
REVIEW_MSG = mt103(beneficiary=PartySpec(name="VLADIMIR KORNILOV"), seed=32)


# --------------------------------------------------------------------------- pair
def test_pair_endpoint(ai_client: TestClient) -> None:
    body = {
        "mt": mt103(beneficiary=PartySpec(name="GOLDEN CRESCENT GENERAL TRADING"), seed=21),
        "mx": pacs008(
            creditor=PartySpec(name="Golden Crescent General Trading FZE Abu Dhabi"), seed=21
        ),
    }
    r = ai_client.post("/v1/screen/pair", json=body, headers=auth(AI_KEY))
    assert r.status_code == 200
    out = r.json()
    assert "TRUNCATION_DETECTED" in out["reason_codes"] and out["truncation_findings"]
    assert out["ai"]["scorer_mode"] == "shadow"
    assert (
        ai_client.get(f"/v1/results/{out['screening_id']}", headers=auth(AI_KEY)).status_code == 200
    )


@pytest.mark.parametrize("body", [{"mt": "x"}, {"mt": "", "mx": ""}, "not json"])
def test_pair_validation(ai_client: TestClient, body: Any) -> None:
    content = body if isinstance(body, str) else json.dumps(body)
    assert ai_client.post("/v1/screen/pair", content=content, headers=H()).status_code == 422


# --------------------------------------------------------------------------- batch
def _batch_items(n: int) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for i in range(n):
        if i % 3 == 0:
            items.append({"format": "MT", "message": mt103(seed=100 + i), "ref": f"r{i}"})
        elif i % 3 == 1:
            items.append({"format": "MX", "message": pacs008(seed=100 + i), "ref": f"r{i}"})
        else:
            items.append(
                {
                    "format": "ENTITY",
                    "entity": {"name": "Kim Chol Song", "entity_type": "individual"},
                    "ref": f"r{i}",
                }
            )
    return items


def _wait(client: TestClient, job_id: str, key: str = AI_KEY) -> dict[str, Any]:
    client.app.state.batch.wait(job_id, timeout=120)  # type: ignore[attr-defined]
    return client.get(f"/v1/jobs/{job_id}", headers=auth(key)).json()


@pytest.mark.scenario("K.1")
def test_batch_completes_with_per_item_results(ai_client: TestClient) -> None:
    r = ai_client.post("/v1/screen/batch", json={"items": _batch_items(30)}, headers=auth(AI_KEY))
    assert r.status_code == 202
    acc = r.json()
    assert (
        acc["state"] == "queued"
        and acc["total"] == 30
        and acc["status_url"] == f"/v1/jobs/{acc['job_id']}"
    )
    job = _wait(ai_client, acc["job_id"])
    assert job["state"] == "completed" and job["processed"] == 30 and len(job["items"]) == 30
    assert [it["item_index"] for it in job["items"]] == list(range(30))
    assert job["counts"].get("BLOCK") == 10  # the entity items
    assert sum(job["counts"].values()) == 30
    one = job["items"][2]
    assert one["ref"] == "r2" and one["decision"] == "BLOCK"
    stored = ai_client.get(f"/v1/results/{one['screening_id']}", headers=auth(AI_KEY))
    assert stored.status_code == 200 and stored.json()["decision"] == "BLOCK"
    page = ai_client.get(f"/v1/jobs/{acc['job_id']}?limit=5&offset=10", headers=auth(AI_KEY)).json()
    assert [it["item_index"] for it in page["items"]] == [10, 11, 12, 13, 14]


@pytest.mark.scenario("K.2")
def test_batch_with_invalid_items(ai_client: TestClient) -> None:
    items = [
        {"format": "MT", "message": mt103(seed=1)},
        {"format": "MT", "message": "garbage that is not an MT message"},
        {"format": "XLS", "message": "x"},
        {"format": "ENTITY", "entity": {"name": ""}},
        {"format": "MX"},
        {"format": "MX", "message": "<Document><broken"},
    ]
    job = _wait(
        ai_client,
        ai_client.post("/v1/screen/batch", json={"items": items}, headers=auth(AI_KEY)).json()[
            "job_id"
        ],
    )
    assert job["state"] == "completed"
    decisions = [it["decision"] for it in job["items"]]
    assert decisions[0] == "PASS"
    for it in job["items"][1:]:
        assert it["decision"] != "PASS" and "PARSE_FAILED" in it["reason_codes"], it
        assert it["screening_id"]  # every item is persisted and audited
    assert job["items"][2]["error"] and job["items"][3]["error"]


def _capture_transport(store: list[httpx.Request], statuses: list[int]) -> httpx.MockTransport:
    def handler(req: httpx.Request) -> httpx.Response:
        store.append(req)
        return httpx.Response(statuses[min(len(store) - 1, len(statuses) - 1)])

    return httpx.MockTransport(handler)


@pytest.mark.scenario("K.4")
def test_webhook_is_signed_and_verifiable(ai_client: TestClient) -> None:
    sent: list[httpx.Request] = []
    ai_client.app.state.batch.transport = _capture_transport(sent, [200])  # type: ignore[attr-defined]
    r = ai_client.post(
        "/v1/screen/batch",
        json={"items": _batch_items(3), "webhook_url": "https://hooks.test/screening"},
        headers=auth(AI_KEY),
    )
    job = _wait(ai_client, r.json()["job_id"])
    assert job["webhook_state"] == "delivered" and job["webhook_attempts"] == 1
    req = sent[0]
    sig = req.headers[SIGNATURE_HEADER]
    assert verify_signature(WEBHOOK_SECRET, req.content, sig)
    assert not verify_signature("wrong-secret", req.content, sig)
    assert not verify_signature(WEBHOOK_SECRET, req.content + b" ", sig)  # tampered body
    t = int(sig.split(",")[0][2:])
    assert not verify_signature(WEBHOOK_SECRET, req.content, sig, now=t + 3600)  # replay window
    payload = json.loads(req.content)
    assert payload["event"] == "batch.completed" and payload["job_id"] == job["job_id"]
    assert len(payload["items"]) == 3 and "message" not in json.dumps(payload["items"])


@pytest.mark.scenario("K.3")
def test_webhook_down_retries_with_backoff_and_job_stays_queryable(ai_client: TestClient) -> None:
    sent: list[httpx.Request] = []
    sleeps: list[float] = []
    proc = ai_client.app.state.batch  # type: ignore[attr-defined]
    proc.transport = _capture_transport(sent, [503])
    proc.sleep = sleeps.append
    tenant = ai_client.app.state.service.config.tenant("ai")  # type: ignore[attr-defined]
    tenant.batch.webhook_backoff_s = 0.5
    try:
        r = ai_client.post(
            "/v1/screen/batch",
            json={"items": _batch_items(2), "webhook_url": "https://hooks.test/down"},
            headers=auth(AI_KEY),
        )
        job = _wait(ai_client, r.json()["job_id"])
    finally:
        tenant.batch.webhook_backoff_s = 0.0
    assert job["state"] == "completed" and job["webhook_state"] == "failed"
    assert (
        job["webhook_attempts"] == 3 and len(sent) == 3 and job["webhook_last_error"] == "HTTP 503"
    )
    assert sleeps == [0.5, 1.0]  # exponential backoff between the 3 attempts
    assert [r.headers["X-Swift-Screening-Attempt"] for r in sent] == ["1", "2", "3"]
    assert len(job["items"]) == 2


def test_webhook_network_error_then_recovery(ai_client: TestClient) -> None:
    calls: list[int] = []

    def flaky(req: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("refused", request=req)
        return httpx.Response(204)

    ai_client.app.state.batch.transport = httpx.MockTransport(flaky)  # type: ignore[attr-defined]
    r = ai_client.post(
        "/v1/screen/batch",
        json={"items": _batch_items(1), "webhook_url": "https://hooks.test/x"},
        headers=auth(AI_KEY),
    )
    job = _wait(ai_client, r.json()["job_id"])
    assert job["webhook_state"] == "delivered" and job["webhook_attempts"] == 2


@pytest.mark.parametrize(
    "body,status",
    [
        ({"items": []}, 422),
        (
            {"items": [{"format": "MT", "message": "x"}], "webhook_url": "https://evil.example/x"},
            422,
        ),
        ({"items": [{"format": "MT", "message": "x"}], "webhook_url": "file:///etc/passwd"}, 422),
        ({"nope": 1}, 422),
    ],
)
def test_batch_request_validation(ai_client: TestClient, body: dict[str, Any], status: int) -> None:
    assert ai_client.post("/v1/screen/batch", json=body, headers=auth(AI_KEY)).status_code == status


def test_batch_limits_and_tenant_isolation(ai_client: TestClient) -> None:
    tenant = ai_client.app.state.service.config.tenant("ai")  # type: ignore[attr-defined]
    tenant.batch.max_items = 2
    try:
        r = ai_client.post(
            "/v1/screen/batch", json={"items": _batch_items(3)}, headers=auth(AI_KEY)
        )
        assert r.status_code == 413
    finally:
        tenant.batch.max_items = 10_000
    # Phase 1 tenant without webhook config: webhook rejected, batch itself allowed
    r = ai_client.post(
        "/v1/screen/batch",
        json={"items": _batch_items(1), "webhook_url": "https://hooks.test/x"},
        headers=auth(TEST_KEY),
    )
    assert r.status_code == 422
    job_id = ai_client.post(
        "/v1/screen/batch", json={"items": _batch_items(1)}, headers=auth(AI_KEY)
    ).json()["job_id"]
    _wait(ai_client, job_id)
    assert ai_client.get(f"/v1/jobs/{job_id}", headers=auth(AI_OTHER_KEY)).status_code == 404
    assert ai_client.get("/v1/jobs/job_unknown", headers=auth(AI_KEY)).status_code == 404


def test_unfinished_jobs_marked_failed_on_restart(
    ai_service: ScreeningService, ai_config: AppConfig
) -> None:
    from swift_screening.batch import BatchProcessor
    from swift_screening.storage.db import Phase2Store

    Phase2Store(ai_service.db).create_job(  # type: ignore[arg-type]
        {
            "job_id": "job_stuck",
            "tenant_id": "ai",
            "state": "running",
            "total": 5,
            "processed": 2,
            "created_at": datetime.now(UTC),
        }
    )
    proc = BatchProcessor(ai_service)
    tenant = ai_config.tenant("ai")
    assert tenant is not None
    job = proc.status(tenant, "job_stuck")
    assert job is not None and job["state"] == "failed" and "restart" in job["error"]
    proc.shutdown()


def test_batch_and_cases_need_a_database(store: ListStore, ai_config: AppConfig) -> None:
    with TestClient(create_app(ScreeningService(store, ai_config), ai_config)) as c:
        assert (
            c.post(
                "/v1/screen/batch", json={"items": _batch_items(1)}, headers=auth(AI_KEY)
            ).status_code
            == 503
        )
        assert c.get("/v1/alerts", headers=auth(AI_KEY)).status_code == 503
        assert c.get("/v1/feedback", headers=auth(AI_KEY)).status_code == 503


# --------------------------------------------------------------------------- cases
@pytest.mark.scenario("J.1")
def test_review_and_block_open_alerts_with_evidence(ai_client: TestClient) -> None:
    passed = screen_mt(ai_client, mt103(seed=40))
    blocked = screen_mt(ai_client, BLOCK_MSG)
    rows = ai_client.get("/v1/alerts", headers=auth(AI_KEY)).json()
    assert {a["screening_id"] for a in rows} == {blocked["screening_id"]}  # PASS opens no alert
    a = rows[0]
    assert a["status"] == "open" and a["decision"] == "BLOCK" and a["hit_count"] >= 1
    assert a["sla_breached"] is False and a["max_score"] == 1.0
    detail = ai_client.get(f"/v1/alerts/{a['alert_id']}", headers=auth(AI_KEY)).json()
    ev = detail["evidence"][0]
    assert ev["entry_id"] == "FX-0007" and ev["input_value"] == "KIM CHOL SONG"
    assert ev["input_highlights"] == [[0, 3], [4, 8], [9, 13]]
    assert detail["result"]["screening_id"] == blocked["screening_id"]
    assert passed["decision"] == "PASS"


def test_alert_filters(ai_client: TestClient) -> None:
    screen_mt(ai_client, BLOCK_MSG)
    screen_mt(ai_client, REVIEW_MSG)
    assert {
        a["decision"]
        for a in ai_client.get("/v1/alerts?decision=REVIEW", headers=auth(AI_KEY)).json()
    } == {"REVIEW"}
    assert ai_client.get("/v1/alerts?status=closed_true_match", headers=auth(AI_KEY)).json() == []
    assert ai_client.get("/v1/alerts?status=bogus", headers=auth(AI_KEY)).status_code == 422
    assert len(ai_client.get("/v1/alerts?status=active&limit=1", headers=auth(AI_KEY)).json()) == 1


def _dispose(
    client: TestClient,
    alert_id: str,
    disposition: str,
    analyst: str,
    reason: str = "checked DOB and country",
) -> httpx.Response:
    return client.post(
        f"/v1/alerts/{alert_id}/disposition",
        json={"disposition": disposition, "reason": reason, "analyst_id": analyst},
        headers=auth(AI_KEY),
    )


def _approve(
    client: TestClient, alert_id: str, analyst: str, approve: bool = True
) -> httpx.Response:
    return client.post(
        f"/v1/alerts/{alert_id}/approval",
        json={"approve": approve, "reason": "second review agrees", "analyst_id": analyst},
        headers=auth(AI_KEY),
    )


@pytest.mark.scenario("J.2")
@pytest.mark.scenario("J.5")
def test_false_positive_on_low_score_review_closes_and_feeds_training(
    ai_client: TestClient,
) -> None:
    scr = screen_mt(ai_client, REVIEW_MSG)
    a = alert_for(ai_client, scr["screening_id"])
    assert a["decision"] == "REVIEW" and a["max_score"] < 0.98
    r = _dispose(ai_client, a["alert_id"], "false_positive", "analyst-1")
    assert r.status_code == 200
    out = r.json()
    assert out["status"] == "closed_false_positive" and out["analyst_id"] == "analyst-1"
    assert out["reason"] == "checked DOB and country" and out["closed_at"]
    fb = ai_client.get("/v1/feedback", headers=auth(AI_KEY)).json()
    assert fb and fb[0]["label"] == "false_positive" and fb[0]["source"] == "disposition"
    pair = fb[0]["pair"]
    assert pair["entry_id"] == "FX-0002" and pair["input_value"] == "VLADIMIR KORNILOV"
    assert pair["list_version"] and pair["score"] is not None
    # closed: no second disposition
    assert _dispose(ai_client, a["alert_id"], "true_match", "analyst-2").status_code == 409


@pytest.mark.parametrize(
    "body",
    [
        {"disposition": "false_positive", "analyst_id": "a"},  # no reason (J.2: mandatory)
        {"disposition": "false_positive", "reason": "", "analyst_id": "a"},
        {"disposition": "false_positive", "reason": "ok fine"},  # no analyst
        {"disposition": "maybe", "reason": "ok fine", "analyst_id": "a"},
    ],
)
def test_disposition_validation(ai_client: TestClient, body: dict[str, Any]) -> None:
    a = alert_for(ai_client, screen_mt(ai_client, REVIEW_MSG)["screening_id"])
    assert (
        ai_client.post(
            f"/v1/alerts/{a['alert_id']}/disposition", json=body, headers=auth(AI_KEY)
        ).status_code
        == 422
    )


@pytest.mark.scenario("J.3")
@pytest.mark.scenario("J.4")
def test_block_release_needs_a_different_second_approver(ai_client: TestClient) -> None:
    a = alert_for(ai_client, screen_mt(ai_client, BLOCK_MSG)["screening_id"])
    first = _dispose(ai_client, a["alert_id"], "false_positive", "Analyst-1").json()
    assert first["status"] == "pending_approval" and first["four_eyes_required"] is True
    assert ai_client.get("/v1/feedback", headers=auth(AI_KEY)).json() == []  # not final yet
    same = _approve(ai_client, a["alert_id"], "analyst-1 ")  # same person, other spelling
    assert same.status_code == 409 and "four-eyes" in same.json()["detail"]
    assert _dispose(ai_client, a["alert_id"], "true_match", "analyst-3").status_code == 409
    ok = _approve(ai_client, a["alert_id"], "analyst-2").json()
    assert ok["status"] == "closed_false_positive" and ok["approver_id"] == "analyst-2"
    assert _approve(ai_client, a["alert_id"], "analyst-4").status_code == 409  # nothing pending
    fb = ai_client.get("/v1/feedback", headers=auth(AI_KEY)).json()
    assert fb and fb[0]["analyst_id"] == "Analyst-1"


def test_rejected_release_reopens_and_true_match_closes(ai_client: TestClient) -> None:
    a = alert_for(ai_client, screen_mt(ai_client, BLOCK_MSG)["screening_id"])
    _dispose(ai_client, a["alert_id"], "false_positive", "a1")
    back = _approve(ai_client, a["alert_id"], "a2", approve=False).json()
    assert back["status"] == "open" and back["disposition"] is None
    info = _dispose(ai_client, a["alert_id"], "needs_info", "a1").json()
    assert info["status"] == "needs_info"
    done = _dispose(ai_client, a["alert_id"], "true_match", "a1").json()
    assert done["status"] == "closed_true_match"
    fb = ai_client.get("/v1/feedback", headers=auth(AI_KEY)).json()
    assert {f["label"] for f in fb} == {"true_match"}


@pytest.mark.scenario("J.6")
def test_sla_breach_is_flagged(ai_client: TestClient) -> None:
    a = alert_for(ai_client, screen_mt(ai_client, REVIEW_MSG)["screening_id"])
    cases = ai_client.app.state.cases  # type: ignore[attr-defined]
    cases.clock = lambda: datetime.now(UTC) + timedelta(hours=25)
    try:
        rows = ai_client.get("/v1/alerts?sla_breached=true", headers=auth(AI_KEY)).json()
        assert [r["alert_id"] for r in rows] == [a["alert_id"]] and rows[0]["sla_breached"]
        _dispose(ai_client, a["alert_id"], "true_match", "a1")
        closed = ai_client.get(f"/v1/alerts/{a['alert_id']}", headers=auth(AI_KEY)).json()
        assert closed["sla_breached"] is False  # closed alerts are never escalated
    finally:
        cases.clock = lambda: datetime.now(UTC)
    assert ai_client.get("/v1/alerts?sla_breached=true", headers=auth(AI_KEY)).json() == []


def test_alerts_are_tenant_scoped(ai_client: TestClient) -> None:
    a = alert_for(ai_client, screen_mt(ai_client, BLOCK_MSG)["screening_id"])
    assert (
        ai_client.get(f"/v1/alerts/{a['alert_id']}", headers=auth(AI_OTHER_KEY)).status_code == 404
    )
    assert _dispose_as(ai_client, a["alert_id"], AI_OTHER_KEY).status_code == 404
    assert ai_client.get("/v1/alerts", headers=auth(AI_OTHER_KEY)).json() == []


def _dispose_as(client: TestClient, alert_id: str, key: str) -> httpx.Response:
    return client.post(
        f"/v1/alerts/{alert_id}/disposition",
        json={"disposition": "true_match", "reason": "x y z", "analyst_id": "a"},
        headers=auth(key),
    )


def test_phase1_tenant_gets_alerts_too(client: TestClient) -> None:
    r = client.post(
        "/v1/screen/mt",
        content=BLOCK_MSG.encode(),
        headers={**auth(TEST_KEY), "Content-Type": "text/plain"},
    )
    assert r.json()["ai"] is None  # no AI block for Phase 1 tenants
    assert (
        client.get("/v1/alerts", headers=auth(TEST_KEY)).json()[0]["screening_id"]
        == r.json()["screening_id"]
    )


def test_audit_chain_covers_case_actions(ai_client: TestClient, db: Database) -> None:
    a = alert_for(ai_client, screen_mt(ai_client, BLOCK_MSG)["screening_id"])
    _dispose(ai_client, a["alert_id"], "false_positive", "a1")
    _approve(ai_client, a["alert_id"], "a2")
    ok, bad, n = db.verify_chain()
    assert ok and bad is None and n >= 3
    from sqlalchemy import select

    from swift_screening.storage.db import AuditRow

    with db.session() as s:
        events = [r.event_type for r in s.scalars(select(AuditRow).order_by(AuditRow.seq))]
        payloads = [r.payload_json for r in s.scalars(select(AuditRow))]
    assert events[-2:] == ["disposition", "four_eyes_approval"]
    assert not any("checked DOB" in p for p in payloads)  # reasons are hashed, not stored


# --------------------------------------------------------------------------- feedback endpoint
def test_feedback_endpoint(ai_client: TestClient) -> None:
    scr = screen_mt(ai_client, BLOCK_MSG)
    hit_id = scr["hits"][0]["hit_id"]
    r = ai_client.post(
        f"/v1/feedback/{scr['screening_id']}",
        json={
            "label": "true_match",
            "reason": "confirmed by passport",
            "analyst_id": "a9",
            "hit_ids": [hit_id],
        },
        headers=auth(AI_KEY),
    )
    assert r.status_code == 201
    out = r.json()
    assert len(out) == 1 and out[0]["hit_id"] == hit_id and out[0]["source"] == "feedback_api"
    assert out[0]["pair"]["entry_id"] == "FX-0007"
    bad = ai_client.post(
        f"/v1/feedback/{scr['screening_id']}",
        json={"label": "true_match", "reason": "xyz", "analyst_id": "a", "hit_ids": ["hit_99"]},
        headers=auth(AI_KEY),
    )
    assert bad.status_code == 422
    clean = screen_mt(ai_client, mt103(seed=41))
    assert (
        ai_client.post(
            f"/v1/feedback/{clean['screening_id']}",
            json={"label": "false_positive", "reason": "xyz", "analyst_id": "a"},
            headers=auth(AI_KEY),
        ).status_code
        == 422
    )
    assert (
        ai_client.post(
            "/v1/feedback/scr_unknown",
            json={"label": "false_positive", "reason": "xyz", "analyst_id": "a"},
            headers=auth(AI_KEY),
        ).status_code
        == 404
    )
    assert (
        ai_client.post(
            f"/v1/feedback/{scr['screening_id']}",
            json={"label": "true_match", "reason": "xyz", "analyst_id": "a"},
            headers=auth(AI_OTHER_KEY),
        ).status_code
        == 404
    )


def test_feedback_from_stateless_tenant_has_no_input_value(
    store: ListStore, ai_config: AppConfig, db: Database
) -> None:
    from tests.conftest import STATELESS_KEY

    with TestClient(create_app(ScreeningService(store, ai_config, db), ai_config)) as c:
        scr = screen_mt(c, BLOCK_MSG, key=STATELESS_KEY)
        r = c.post(
            f"/v1/feedback/{scr['screening_id']}",
            json={"label": "true_match", "reason": "xyz", "analyst_id": "a"},
            headers=auth(STATELESS_KEY),
        )
        assert r.status_code == 201 and r.json()[0]["pair"]["input_value"] is None


# --------------------------------------------------------------------------- explanations / status / ui
def test_explain_endpoint_llm_and_template(ai_client: TestClient, client: TestClient) -> None:
    scr = screen_mt(ai_client, BLOCK_MSG)
    r = ai_client.post(f"/v1/results/{scr['screening_id']}/explain", headers=auth(AI_KEY))
    assert r.status_code == 200
    out = r.json()
    assert (
        out["source"] == "llm"
        and out["prompt_version"] == "explain_hits.v1"
        and "hit_1" in out["explanation"]
    )
    assert ai_client.post("/v1/results/scr_nope/explain", headers=auth(AI_KEY)).status_code == 404
    # Phase 1 tenant: explain disabled -> deterministic template
    p1 = client.post(
        "/v1/screen/mt",
        content=BLOCK_MSG.encode(),
        headers={**auth(TEST_KEY), "Content-Type": "text/plain"},
    ).json()
    t = client.post(f"/v1/results/{p1['screening_id']}/explain", headers=auth(TEST_KEY)).json()
    assert t["source"] == "template" and "FX-0007" in t["explanation"]


@pytest.mark.scenario("G.9")
def test_explain_endpoint_rejects_hallucination(
    store: ListStore, ai_config: AppConfig, db: Database
) -> None:
    liar = ScriptedLLMProvider(["hit_1 matched FIXTURE_SANCTIONS FX-0999 'Somebody Else'."])
    with TestClient(create_app(ScreeningService(store, ai_config, db, llm=liar), ai_config)) as c:
        scr = screen_mt(c, BLOCK_MSG)
        out = c.post(f"/v1/results/{scr['screening_id']}/explain", headers=auth(AI_KEY)).json()
        assert out["source"] == "template" and "FX-0999" not in out["explanation"]
        assert out["rejected_reason"]
        assert db.verify_chain()[0]


def test_ai_status(ai_client: TestClient, client: TestClient) -> None:
    s = ai_client.get("/v1/ai/status", headers=auth(AI_KEY)).json()
    assert s["llm_provider"] == "local-heuristic" and s["llm_configured"] and not s["llm_external"]
    assert s["llm_circuit"] == "closed" and s["scorer_version"] == "precision-scorer-v1"
    assert s["prompt_versions"]["extract_entities"] == "extract_entities.v1"
    assert s["tenant"]["batch"]["webhooks_enabled"] is True
    assert "webhook_secret" not in json.dumps(s)
    p1 = client.get("/v1/ai/status", headers=auth(TEST_KEY)).json()
    assert p1["llm_provider"] == "null" and p1["scorer_version"] is None
    assert ai_client.get("/v1/ai/status").status_code == 401


def test_new_endpoints_require_auth(ai_client: TestClient) -> None:
    for method, path in [
        ("post", "/v1/screen/pair"),
        ("post", "/v1/screen/batch"),
        ("get", "/v1/jobs/x"),
        ("get", "/v1/alerts"),
        ("get", "/v1/alerts/x"),
        ("post", "/v1/alerts/x/disposition"),
        ("post", "/v1/alerts/x/approval"),
        ("post", "/v1/feedback/x"),
        ("get", "/v1/feedback"),
        ("post", "/v1/results/x/explain"),
    ]:
        assert getattr(ai_client, method)(path).status_code == 401, path


def test_ui_is_served(ai_client: TestClient) -> None:
    r = ai_client.get("/ui")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert "/v1/alerts" in r.text and r.headers["x-content-type-options"] == "nosniff"


def test_screening_latency_with_ai_layer(ai_client: TestClient) -> None:
    t0 = time.perf_counter()
    for i in range(10):
        screen_mt(ai_client, mt103(remittance="INVOICE 7 FOR PARTS", seed=200 + i))
    assert (time.perf_counter() - t0) / 10 < 1.0
