"""Phase 3 chaos tests (Agent.md section 5.L, exit gate: "chaos tests all end in fail-closed
outcomes, with no PASS during a fault").

Faults are injected at the dependency boundaries with ``FAULTS`` (see health/faults.py) or by
breaking the real dependency (corrupt files, missing snapshots, skewed clocks). Required
dependencies (database, candidate index, lists, latency budget, policy engine) must never yield a
PASS while faulty. Additive layers (semantic matcher, shadow scorer) fall back to the
deterministic baseline with a reason code, exactly as scenarios L.3 / L.4 specify; messages with a
listed name still hit through the deterministic layer.
"""

from __future__ import annotations

import gzip
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from swift_screening.api.app import create_app
from swift_screening.batch import BatchItem, BatchProcessor
from swift_screening.config.models import AppConfig, DlqSettings, TenantConfig
from swift_screening.decision.models import Decision
from swift_screening.health.breaker import CircuitBreaker
from swift_screening.health.faults import FAULTS
from swift_screening.lists.connectors.base import ListTooLargeError, fetch_source
from swift_screening.lists.model import ListSnapshot, ListType, WatchlistEntry, content_hash
from swift_screening.lists.registry import connector_for, refresh_list
from swift_screening.lists.store import ListShrinkError, ListStore
from swift_screening.observability.metrics import REGISTRY
from swift_screening.service import ScreeningService
from swift_screening.storage.db import AuditRow, Database, ResultRow, StorageUnavailable
from swift_screening.storage.phase3 import Phase3Store
from swift_screening.synth.generator import PartySpec, mt103, pacs008
from tests.conftest import TEST_KEY, auth, make_ai_config, make_config

SANCTIONED = "VLADIMIR SERGEYEVICH KORNILOV"  # FX-0002, fictional fixture entry
MALFORMED_MT = "{1:F01BANKGB2LAXXX0000000000}{4:\n:20:\n:59:/X\nNO STRUCTURE\n"


def clean_msg(seed: int) -> str:
    return mt103(seed=seed)


def hit_msg(seed: int) -> str:
    return mt103(beneficiary=PartySpec(name=SANCTIONED), seed=seed)


def tenant(cfg: AppConfig, tid: str = "t1") -> TenantConfig:
    t = cfg.tenant(tid)
    assert t is not None
    return t


def alerts_of(svc: ScreeningService, kind: str) -> list[dict[str, Any]]:
    return svc.alerts.recent(kind=kind)


# ---------------------------------------------------------------------------- L.1 database
@pytest.mark.scenario("L.1")
def test_database_down_is_503_never_pass_and_recovers(
    service_db: ScreeningService, config: AppConfig
) -> None:
    with TestClient(create_app(service_db, config)) as c:
        FAULTS.inject("db", StorageUnavailable("connection refused"))
        for seed in (1, 2):
            r = c.post(
                "/v1/screen/mt",
                content=clean_msg(seed).encode(),
                headers={**auth(), "Content-Type": "text/plain"},
            )
            assert r.status_code == 503 and r.headers["Retry-After"]
            assert "PASS" not in r.text
        assert c.get("/readyz").status_code == 503
        FAULTS.clear()
        r = c.post(
            "/v1/screen/mt",
            content=clean_msg(1).encode(),
            headers={**auth(), "Content-Type": "text/plain"},
        )
        assert r.status_code == 200 and r.json()["decision"] == "PASS"
    c.app.state.batch.shutdown(wait=True)  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------- L.2 index
@pytest.mark.scenario("L.2")
def test_index_unavailable_holds_every_message(
    service_db: ScreeningService, config: AppConfig
) -> None:
    t = tenant(config)
    FAULTS.inject("index", MemoryError("index build failed"))
    for seed in range(3):
        for msg in (clean_msg(100 + seed), hit_msg(200 + seed)):
            r = service_db.screen_mt(msg, t)
            assert r.decision != Decision.PASS
            assert "INDEX_UNAVAILABLE" in r.reason_codes
            assert "index->review" in r.degraded
    # the breaker opened after 3 failures: later messages do not even try to build the index
    br = service_db.breakers.get("index")
    assert br.state == "open"
    assert alerts_of(service_db, "INDEX_UNAVAILABLE")
    # recovery: fault gone, cooldown passed -> half-open probe succeeds -> normal screening
    FAULTS.clear()
    br.cooldown_s = 0.0
    r = service_db.screen_mt(clean_msg(999), t)
    assert r.decision == Decision.PASS and br.state == "closed"
    assert service_db.screen_mt(hit_msg(998), t).decision == Decision.BLOCK


@pytest.mark.scenario("L.2")
def test_missing_snapshot_file_fails_closed(tmp_path: Path, config: AppConfig) -> None:
    from tests.conftest import load_fixture_lists

    store = ListStore(tmp_path / "lists")
    load_fixture_lists(store)
    svc = ScreeningService(store, config)
    for p in (tmp_path / "lists").rglob("snapshots/*.json.gz"):
        p.write_bytes(b"corrupt")  # disk damage
    store._cache.clear()
    r = svc.screen_mt(hit_msg(5), tenant(config))
    assert r.decision == Decision.REVIEW and "INDEX_UNAVAILABLE" in r.reason_codes


# ---------------------------------------------------------------------------- L.3 semantic
@pytest.mark.scenario("L.3")
def test_semantic_down_falls_back_to_fuzzy_only(store: ListStore) -> None:
    cfg = make_ai_config()
    t = tenant(cfg, "ai")
    svc = ScreeningService(store, cfg)
    FAULTS.inject("semantic", ConnectionError("vector db unreachable"))
    r = svc.screen_mt(hit_msg(7), t)
    assert "SEMANTIC_UNAVAILABLE" in r.reason_codes
    assert "semantic->fuzzy_only" in r.degraded
    assert r.decision == Decision.BLOCK  # the deterministic layer still finds the listed name
    assert any(h.matched_entry.id == "FX-0002" for h in r.hits)
    assert all("semantic" not in h.candidate_sources for h in r.hits)
    assert alerts_of(svc, "SEMANTIC_UNAVAILABLE")
    FAULTS.clear()
    assert "SEMANTIC_UNAVAILABLE" not in svc.screen_mt(hit_msg(8), t).reason_codes


# ---------------------------------------------------------------------------- L.4 scorer
@pytest.mark.scenario("L.4")
def test_corrupt_scorer_file_falls_back_to_deterministic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from swift_screening.api import main as asgi
    from swift_screening.cli import main
    from swift_screening.settings import Settings
    from tests.conftest import CONFIG

    ROOT = Path(__file__).resolve().parents[2]
    monkeypatch.chdir(ROOT)
    bad = tmp_path / "scorer.json"
    bad.write_text("{ this is not a model", encoding="utf-8")
    for k, v in {
        "CONFIG": str(CONFIG),
        "DATABASE_URL": f"sqlite:///{tmp_path / 'db.sqlite'}",
        "LIST_STORE": str(tmp_path / "lists"),
        "LOG_JSON": "false",
        "SCORER_MODEL_PATH": str(bad),
        "REGISTRY_DIR": str(tmp_path / "registry"),
    }.items():
        monkeypatch.setenv(f"SWIFT_SCREENING_{k}", v)
    assert main(["lists", "load-fixtures"]) == 0
    app = asgi.build_app(Settings())  # must start despite the corrupt model
    with TestClient(app) as c:
        h = {"X-API-Key": "demo-ai-key-change-me", "Content-Type": "text/plain"}
        hit = c.post("/v1/screen/mt", content=hit_msg(3).encode(), headers=h).json()
        clean = c.post("/v1/screen/mt", content=clean_msg(3).encode(), headers=h).json()
        assert hit["decision"] == "BLOCK" and "SCORER_UNAVAILABLE" in hit["reason_codes"]
        assert "scorer->deterministic_only" in hit["degraded"]
        assert all(x["shadow_score"] is None for x in hit["hits"])
        assert clean["decision"] == "PASS"  # shadow scorer never decided anything
        kinds = {a["kind"] for a in c.get("/v1/ops/alerts", headers=h).json()}
        assert "SCORER_UNAVAILABLE" in kinds


# ---------------------------------------------------------------------------- L.5 worker crash
class WorkerCrash(BaseException):
    """Simulates the worker process dying (not an Exception: nothing catches it)."""


@pytest.mark.scenario("L.5")
def test_worker_crash_mid_job_resumes_without_duplicate_audit(
    store: ListStore, config: AppConfig, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    t = tenant(config)
    svc = ScreeningService(store, config, db)
    items = [BatchItem("MT", clean_msg(500 + i), ref=f"m{i}") for i in range(6)]
    items[2] = BatchItem("MT", hit_msg(600), ref="m2")
    proc = BatchProcessor(svc, workers=1)
    real = svc.screen_mt
    calls = {"n": 0}

    def crashing(raw: str, tn: TenantConfig, **kw: Any) -> Any:
        calls["n"] += 1
        r = real(raw, tn, **kw)  # persisted + audited ...
        if calls["n"] == 3:
            raise WorkerCrash  # ... then the process dies before recording the item
        return r

    monkeypatch.setattr(svc, "screen_mt", crashing)
    job = proc.submit(t, items)
    with pytest.raises(WorkerCrash):
        proc.wait(job, timeout=30)
    proc.shutdown(wait=True)
    assert proc.status(t, job)["state"] == "running"  # left behind by the crash
    monkeypatch.setattr(svc, "screen_mt", real)

    restarted = BatchProcessor(svc, workers=1)  # new process: finds and resumes the job
    st = restarted.status(t, job)
    restarted.wait(job, timeout=30)
    st = restarted.status(t, job)
    restarted.shutdown(wait=True)
    assert st["state"] == "completed" and st["processed"] == 6
    assert [i["ref"] for i in st["items"]] == [f"m{i}" for i in range(6)]
    assert {i["ref"]: i["decision"] for i in st["items"]}["m2"] == "BLOCK"
    with db.session() as s:
        n_results = s.query(ResultRow).filter(ResultRow.tenant_id == "t1").count()
        n_audit = s.query(AuditRow).filter(AuditRow.event_type == "screening").count()
    assert n_results == 6 and n_audit == 6  # the crashed item was not screened twice
    assert Phase3Store(db).pending_payloads(job) == []  # bodies dropped once screened
    assert svc.alerts.recent(kind="BATCH_JOB_RESUMED")
    assert db.verify_chain()[0]


# ---------------------------------------------------------------------------- L.6 stale list
@pytest.mark.scenario("L.6")
def test_stale_list_hold_vs_flag(store: ListStore) -> None:
    hold = make_config()
    flag = make_config(lists=tenant(hold).lists.model_copy(update={"stale_action": "flag"}))
    old = datetime.now(UTC) - timedelta(days=10)
    for lid in store.list_ids():
        st = store.state(lid)
        st.last_success_at = old
        store._write_state(st)
    r_hold = ScreeningService(store, hold).screen_mt(clean_msg(1), tenant(hold))
    r_flag = ScreeningService(store, flag).screen_mt(clean_msg(1), tenant(flag))
    assert r_hold.decision == Decision.REVIEW and "LIST_STALE" in r_hold.reason_codes
    assert r_flag.decision == Decision.PASS and "LIST_STALE" in r_flag.reason_codes


# ---------------------------------------------------------------------------- L.7 shrink
def _snap(n: int, version_seed: int) -> ListSnapshot:
    entries = [
        WatchlistEntry(
            list_id="CHAOS_LIST",
            entry_id=f"C-{i}",
            entry_type="individual",
            name=f"Person Number{i} Example{version_seed}",
        )
        for i in range(n)
    ]
    return ListSnapshot(
        list_id="CHAOS_LIST",
        list_type=ListType.SANCTIONS,
        source="test",
        published_at=datetime(2026, 1, version_seed, tzinfo=UTC),
        content_hash=content_hash(entries),
        entries=entries,
    )


@pytest.mark.scenario("L.7")
def test_snapshot_60_percent_smaller_waits_for_approval(tmp_path: Path) -> None:
    store = ListStore(tmp_path)
    store.save(_snap(100, 1))
    current = store.state("CHAOS_LIST").current_version
    with pytest.raises(ListShrinkError):
        store.save(_snap(40, 2))  # 60 % smaller: truncated download?
    st = store.status("CHAOS_LIST", 36)
    assert st.version == current and st.entries == 100  # last good snapshot still screens
    assert st.pending_version is not None
    assert len(store.pending("CHAOS_LIST").entries) == 40  # type: ignore[union-attr]
    store.approve_pending("CHAOS_LIST")  # after a named approver accepted it
    st = store.status("CHAOS_LIST", 36)
    assert st.entries == 40 and st.pending_version is None


# ---------------------------------------------------------------------------- L.8 latency
@pytest.mark.scenario("L.8")
def test_latency_budget_exceeded_is_timeout_review(store: ListStore, db: Database) -> None:
    cfg = make_config(screening_timeout_ms=100)
    svc = ScreeningService(store, cfg, db)
    with TestClient(create_app(svc, cfg)) as c:
        FAULTS.delay("screen", 0.5)
        r = c.post(
            "/v1/screen/mt",
            content=clean_msg(77).encode(),
            headers={**auth(), "Content-Type": "text/plain"},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["decision"] == "REVIEW" and "TIMEOUT" in body["reason_codes"]
        time.sleep(0.6)  # let the slow worker thread finish before the DB goes away
    c.app.state.batch.shutdown(wait=True)  # type: ignore[attr-defined]
    dlq = Phase3Store(db).dlq_list("t1")
    assert any(d["reason"] == "TIMEOUT" for d in dlq)


# ---------------------------------------------------------------------------- L.9 poison message
@pytest.mark.scenario("L.9")
def test_poison_message_goes_to_dlq_alerts_and_replays(
    store: ListStore, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = make_config(dlq=DlqSettings(alert_after=3))
    t = tenant(cfg)
    svc = ScreeningService(store, cfg, db)
    poison = hit_msg(4242)
    import swift_screening.service as svc_mod

    real = svc_mod.extract_subjects

    def crash_on_poison(cpm: Any) -> Any:  # a bug that only this message triggers
        if any(p.name and "KORNILOV" in p.name for p in cpm.parties):
            raise RecursionError("extractor bug")
        return real(cpm)

    monkeypatch.setattr(svc_mod, "extract_subjects", crash_on_poison)
    for _ in range(3):
        r = svc.screen_mt(poison, t)
        assert r.decision == Decision.REVIEW and "INTERNAL_ERROR" in r.reason_codes
    [entry] = Phase3Store(db).dlq_list("t1")
    assert entry["attempts"] == 3 and entry["alerted"] and entry["has_body"]
    assert svc.alerts.recent(kind="DLQ_POISON_MESSAGE")
    # replay while still broken: stays in the queue, still never PASS
    out = svc.replay_dead_letter(t, entry["dlq_id"])
    assert out["dlq"]["status"] == "open" and out["result"].decision != Decision.PASS
    # fix deployed -> replay resolves it, the body is dropped, the real decision is BLOCK
    monkeypatch.setattr(svc_mod, "extract_subjects", real)
    out = svc.replay_dead_letter(t, entry["dlq_id"])
    assert out["dlq"]["status"] == "resolved" and not out["dlq"]["has_body"]
    assert out["result"].decision == Decision.BLOCK
    assert db.verify_chain()[0]


@pytest.mark.scenario("L.9")
def test_stateless_tenant_dlq_never_stores_body(store: ListStore, db: Database) -> None:
    cfg = make_config(stateless=True)
    svc = ScreeningService(store, cfg, db)
    svc.screen_mt(MALFORMED_MT, tenant(cfg))
    [entry] = Phase3Store(db).dlq_list("t1")
    assert entry["reason"] == "PARSE_FAILED" and entry["has_body"] is False  # I.3


# ---------------------------------------------------------------------------- L.10 breaker
@pytest.mark.scenario("L.10")
def test_breaker_opens_half_open_single_probe_recovers_with_metrics() -> None:
    now = [0.0]
    br = CircuitBreaker("chaos-test", threshold=2, cooldown_s=10.0, clock=lambda: now[0])

    def gauge() -> float:
        v = REGISTRY.get_sample_value("swift_screening_breaker_state", {"breaker": "chaos-test"})
        return -1.0 if v is None else v

    assert br.allow() and gauge() == 0
    br.failure()
    br.failure()
    assert br.state == "open" and not br.allow() and gauge() == 2
    now[0] = 11.0
    assert br.state == "half_open"
    assert br.allow() is True  # the single probe ...
    assert br.allow() is False  # ... nobody else until it reports
    assert gauge() == 1
    br.failure()  # probe failed -> open again for a full cooldown
    assert br.state == "open"
    now[0] = 22.0
    assert br.allow()
    br.success()
    assert br.state == "closed" and gauge() == 0
    opened = REGISTRY.get_sample_value(
        "swift_screening_breaker_transitions_total", {"breaker": "chaos-test", "to_state": "open"}
    )
    assert opened == 2


# ---------------------------------------------------------------------------- L.11 clock skew
@pytest.mark.scenario("L.11")
def test_clock_skew_cannot_make_a_list_look_fresh(tmp_path: Path) -> None:
    mono = [1000.0]
    store = ListStore(tmp_path, monotonic=lambda: mono[0])
    t0 = datetime(2026, 6, 1, 12, tzinfo=UTC)
    store.save(_snap(10, 1), now=t0)
    assert not store.status("CHAOS_LIST", 36, now=t0 + timedelta(hours=1)).stale
    # 40 h pass on the monotonic clock, but the wall clock was set back 10 h
    mono[0] += 40 * 3600
    st = store.status("CHAOS_LIST", 36, now=t0 - timedelta(hours=9))
    assert st.stale and st.clock_skew and st.age_hours is not None and st.age_hours >= 40
    # a refresh timestamp in the future is not trusted either
    store2 = ListStore(tmp_path / "b")
    store2.save(_snap(10, 1), now=t0 + timedelta(days=2))
    st2 = store2.status("CHAOS_LIST", 36, now=t0)
    assert st2.stale and st2.clock_skew


@pytest.mark.scenario("L.11")
def test_publisher_timestamp_in_future_is_skew(tmp_path: Path) -> None:
    store = ListStore(tmp_path)
    snap = _snap(5, 1).model_copy(update={"published_at": datetime.now(UTC) + timedelta(days=3)})
    store.save(snap)
    st = store.status("CHAOS_LIST", 36)
    assert st.clock_skew and st.stale


# ---------------------------------------------------------------------------- L.12 config reload
@pytest.mark.scenario("L.12")
def test_invalid_config_on_reload_keeps_last_good(tmp_path: Path, db: Database) -> None:
    from swift_screening.config.models import load_config
    from swift_screening.config.versioning import ConfigManager
    from tests.conftest import CONFIG

    path = tmp_path / "tenants.yaml"
    path.write_text(CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
    good = load_config(path)
    swapped: list[AppConfig] = []
    mgr = ConfigManager(path, good, db=db, on_swap=swapped.append)
    path.write_text("tenants: [ {tenant_id: demo, thresholds: {review: 7}} ]", encoding="utf-8")
    res = mgr.reload()
    assert res["applied"] is False and res["reason"] == "invalid"
    assert mgr.current is good and not swapped
    assert mgr.alerts.recent(kind="CONFIG_RELOAD_FAILED")
    path.write_text("not: [valid", encoding="utf-8")
    assert mgr.reload()["reason"] == "invalid"
    assert mgr.current is good


# ---------------------------------------------------------------------------- L.13 huge list
@pytest.mark.scenario("L.13")
def test_oversized_list_source_is_rejected_last_good_kept(tmp_path: Path) -> None:
    from tests.conftest import FIXTURES

    store = ListStore(tmp_path / "lists")
    conn = connector_for("json", "FIXTURE_SANCTIONS", ListType.SANCTIONS)
    refresh_list(store, conn, str(FIXTURES / "fixture_sanctions.json"))
    before = store.state("FIXTURE_SANCTIONS").current_version
    huge = tmp_path / "huge.json"
    huge.write_bytes(b"[" + b" " * 5000 + b"]")
    with pytest.raises(ListTooLargeError):
        fetch_source(str(huge), max_bytes=1000)
    # streamed download stops at the cap instead of buffering the whole body
    sent = {"bytes": 0}

    def stream(_: httpx.Request) -> httpx.Response:
        def chunks() -> Any:
            for _ in range(1000):
                sent["bytes"] += 1024
                yield b"x" * 1024

        return httpx.Response(200, content=chunks())

    client = httpx.Client(transport=httpx.MockTransport(stream))
    with pytest.raises(ListTooLargeError):
        fetch_source("https://lists.test/big.xml", client=client, max_bytes=10_000, retries=1)
    assert sent["bytes"] < 20_000  # stopped early: memory stays bounded
    assert store.state("FIXTURE_SANCTIONS").current_version == before


@pytest.mark.scenario("L.13")
def test_list_parsing_streams_records(tmp_path: Path) -> None:
    """iter_records clears each record after use: a 20k-record XML parses without keeping the
    element tree (peak traced memory stays far below the document's in-memory tree size)."""
    import tracemalloc

    from swift_screening.lists.connectors.base import iter_records

    rec = "<entry><name>Person {i} Example</name><id>{i}</id></entry>"
    data = ("<list>" + "".join(rec.format(i=i) for i in range(20_000)) + "</list>").encode()
    tracemalloc.start()
    n = sum(1 for _ in iter_records(data, "entry"))
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert n == 20_000
    assert peak < len(data) * 3  # an unstreamed lxml tree would need many times the input


# ---------------------------------------------------------------------------- L.14 mixed versions
@pytest.mark.scenario("L.14")
def test_partial_deploy_replay_works_across_versions(
    store: ListStore, config: AppConfig, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    import swift_screening.service as svc_mod

    t = tenant(config)
    svc = ScreeningService(store, config, db)
    msg = hit_msg(31337)
    monkeypatch.setattr(svc_mod, "ENGINE_VERSION", "swift-screening-old")
    stored = svc.screen_mt(msg, t)
    assert stored.engine_version == "swift-screening-old"
    # new pods roll out (new engine) and a list gets a new version in the meantime
    monkeypatch.setattr(svc_mod, "ENGINE_VERSION", "swift-screening-new")
    snap = store.current("FIXTURE_SANCTIONS")
    assert snap is not None
    newer = snap.model_copy(
        update={"published_at": datetime(2030, 1, 1, tzinfo=UTC), "content_hash": "x" * 64}
    )
    store.save(newer, force=True)
    svc.invalidate()
    out = svc.replay_result(t, stored.screening_id, msg.encode(), "MT")
    assert out["same_decision"] and out["result"].decision == stored.decision
    assert out["list_versions"] == stored.list_versions  # pinned to what was recorded
    assert out["version_differences"] == ["engine_version"]
    with pytest.raises(ValueError):
        svc.replay_result(t, stored.screening_id, b"other input", "MT")


# ---------------------------------------------------------------------------- policy engine down
@pytest.mark.scenario("L.1")
def test_opa_unreachable_never_passes(store: ListStore) -> None:
    from swift_screening.adapters import PythonPolicyEngine
    from swift_screening.config.models import PolicySettings
    from swift_screening.decision.opa import OpaPolicyEngine

    cfg = make_config(policy=PolicySettings(engine="opa"))
    t = tenant(cfg)

    def refuse(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("opa down")

    opa = OpaPolicyEngine(
        "http://opa.test", PythonPolicyEngine(), transport=httpx.MockTransport(refuse)
    )
    svc = ScreeningService(store, cfg, policy_engines={"opa": opa})
    for seed in range(4):
        r = svc.screen_mt(clean_msg(seed), t)
        assert r.decision == Decision.REVIEW
        assert "POLICY_ENGINE_UNAVAILABLE" in r.reason_codes
    assert opa.breaker.state == "open"
    # not configured at all: the same fail-closed outcome
    bare = ScreeningService(store, cfg)
    r = bare.screen_mx(pacs008(), t)
    assert r.decision == Decision.REVIEW and r.rule_set_version == "unavailable-opa"


def test_gzip_helpers_are_used_for_pending(tmp_path: Path) -> None:
    """Pending snapshots are stored like snapshots (gzip JSON) so they survive a restart."""
    store = ListStore(tmp_path)
    store.save(_snap(50, 1))
    with pytest.raises(ListShrinkError):
        store.save(_snap(10, 3))
    [p] = list((tmp_path / "CHAOS_LIST" / "pending").glob("*.json.gz"))
    assert len(json.loads(gzip.decompress(p.read_bytes()))["entries"]) == 10
    assert ListStore(tmp_path).pending("CHAOS_LIST") is not None


def test_faults_do_not_leak_between_tests() -> None:
    assert FAULTS.active() == []
    s = ScreeningService(ListStore(Path(".")), AppConfig(tenants=[]))
    assert s.breakers.all() == []
    _ = TEST_KEY
