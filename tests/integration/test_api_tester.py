"""Browser API tester at ``/``: page, engine script, Postman catalog, opt-out, and an end-to-end
run of both Postman collections through the page's own engine (needs Node, else skipped)."""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

from swift_screening.api.app import create_app
from swift_screening.cli import main
from swift_screening.config.models import AppConfig
from swift_screening.service import ScreeningService
from tests.conftest import CONFIG

ROOT = Path(__file__).resolve().parents[2]
POSTMAN = ROOT / "postman"
PHASE1 = POSTMAN / "swift-screening.postman_collection.json"
PHASE2 = POSTMAN / "swift-screening-phase2.postman_collection.json"
PHASE3 = POSTMAN / "swift-screening-phase3.postman_collection.json"
ENV = POSTMAN / "swift-screening.local.postman_environment.json"


@pytest.fixture
def tester(service_db: ScreeningService, config: AppConfig) -> Iterator[TestClient]:
    with TestClient(create_app(service_db, config, postman_dir=POSTMAN)) as c:
        yield c
    c.app.state.batch.shutdown(wait=True)  # type: ignore[attr-defined]


def test_page_and_engine_served(tester: TestClient) -> None:
    r = tester.get("/")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "API Tester" in r.text and "/tester/engine.js" in r.text
    assert r.headers["x-content-type-options"] == "nosniff"
    js = tester.get("/tester/engine.js")
    assert js.status_code == 200
    assert js.headers["content-type"].startswith("application/javascript")
    assert "PostmanEngine" in js.text


def test_catalog_lists_repo_collections_and_environment(tester: TestClient) -> None:
    cat = tester.get("/tester/catalog").json()
    assert cat["available"] is True and cat["errors"] == []
    assert [c["name"] for c in cat["collections"]] == [
        "swift-screening (Phase 1)",
        "swift-screening (Phase 2)",
        "swift-screening (Phase 3)",
    ]
    assert all("path" not in c for c in cat["collections"])  # no server paths leak
    # The workspace YAML mirrors the exported JSON environment: listed once.
    assert len(cat["environments"]) == 1
    env = cat["environments"][0]
    assert {v["key"] for v in env["values"]} == {"baseUrl", "apiKey", "aiApiKey", "p3ApiKey"}


def test_collection_by_id_only(tester: TestClient) -> None:
    r = tester.get("/tester/collections/" + PHASE1.name)
    assert r.status_code == 200
    assert r.json() == json.loads(PHASE1.read_text(encoding="utf-8"))
    assert tester.get("/tester/collections/nope.postman_collection.json").status_code == 404
    assert tester.get("/tester/collections/..%2Fpyproject.toml").status_code == 404
    assert tester.get("/tester/collections/../pyproject.toml").status_code == 404


def test_tester_not_in_openapi(tester: TestClient) -> None:
    paths = tester.get("/openapi.json").json()["paths"]
    assert "/" not in paths and not any(p.startswith("/tester") for p in paths)


def test_catalog_without_postman_dir(service_db: ScreeningService, config: AppConfig) -> None:
    with TestClient(create_app(service_db, config)) as c:
        assert c.get("/").status_code == 200  # page still usable with file import
        cat = c.get("/tester/catalog").json()
        assert cat == {"collections": [], "environments": [], "errors": [], "available": False}


def test_catalog_reports_broken_files(
    tmp_path: Path, service_db: ScreeningService, config: AppConfig
) -> None:
    (tmp_path / "bad.postman_collection.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "ok.postman_collection.json").write_text(
        json.dumps({"info": {"name": "Ok"}, "item": []}), encoding="utf-8"
    )
    (tmp_path / "environments").mkdir()
    (tmp_path / "environments" / "e.yaml").write_text(
        "name: yaml env\nvalues:\n  - key: baseUrl\n    value: http://x\n  - key: k\n",
        encoding="utf-8",
    )
    (tmp_path / "environments" / "broken.yaml").write_text("- just a list", encoding="utf-8")
    with TestClient(create_app(service_db, config, postman_dir=tmp_path)) as c:
        cat = c.get("/tester/catalog").json()
    assert [x["name"] for x in cat["collections"]] == ["Ok"]
    assert [e["name"] for e in cat["environments"]] == ["yaml env"]
    assert cat["environments"][0]["values"][1] == {
        "key": "k",
        "value": "",
        "type": "default",
        "enabled": True,
    }
    assert len(cat["errors"]) == 2


def test_tester_can_be_disabled(service_db: ScreeningService, config: AppConfig) -> None:
    with TestClient(create_app(service_db, config, api_tester=False, postman_dir=POSTMAN)) as c:
        assert c.get("/").status_code == 404
        assert c.get("/tester/catalog").status_code == 404
        assert c.get("/tester/engine.js").status_code == 404
        assert c.get("/healthz").status_code == 200


def test_settings_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from swift_screening.api import main as asgi
    from swift_screening.settings import Settings

    monkeypatch.chdir(ROOT)
    monkeypatch.setenv("SWIFT_SCREENING_CONFIG", str(CONFIG))
    monkeypatch.setenv("SWIFT_SCREENING_DATABASE_URL", f"sqlite:///{tmp_path / 'a.db'}")
    monkeypatch.setenv("SWIFT_SCREENING_REGISTRY_DIR", str(tmp_path / "registry"))
    monkeypatch.setenv("SWIFT_SCREENING_LIST_STORE", str(tmp_path / "lists"))
    monkeypatch.setenv("SWIFT_SCREENING_LOG_JSON", "false")
    monkeypatch.setenv("SWIFT_SCREENING_API_TESTER", "false")
    with TestClient(asgi.build_app(Settings())) as c:
        assert c.get("/").status_code == 404
    monkeypatch.setenv("SWIFT_SCREENING_API_TESTER", "true")
    with TestClient(asgi.build_app(Settings())) as c:
        assert len(c.get("/tester/catalog").json()["collections"]) == 3


# ------------------------------------------------------------------------- end to end (Node)
NODE = shutil.which("node")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def live_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    from swift_screening.api import main as asgi
    from swift_screening.settings import Settings

    monkeypatch.chdir(ROOT)
    monkeypatch.setenv("SWIFT_SCREENING_CONFIG", str(CONFIG))
    monkeypatch.setenv("SWIFT_SCREENING_DATABASE_URL", f"sqlite:///{tmp_path / 'e2e.db'}")
    monkeypatch.setenv("SWIFT_SCREENING_REGISTRY_DIR", str(tmp_path / "registry"))
    monkeypatch.setenv("SWIFT_SCREENING_LIST_STORE", str(tmp_path / "lists"))
    monkeypatch.setenv("SWIFT_SCREENING_LOG_JSON", "false")
    assert main(["lists", "load-fixtures"]) == 0
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(asgi.build_app(Settings()), host="127.0.0.1", port=port, log_level="error")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started:
        assert time.monotonic() < deadline, "server did not start"
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=20)


def _run_engine(base: str, *collections: Path) -> subprocess.CompletedProcess[str]:
    assert NODE is not None
    return subprocess.run(
        [
            NODE,
            str(ROOT / "tools" / "run_tester_engine.mjs"),
            base,
            str(ENV),
            *map(str, collections),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=300,
        check=False,
    )


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_browser_engine_runs_every_collection_green(live_server: str) -> None:
    proc = _run_engine(live_server, PHASE1, PHASE2, PHASE3)
    assert proc.returncode == 0, proc.stdout[-4000:] + proc.stderr[-2000:]
    totals = json.loads(proc.stdout.strip().splitlines()[-1])
    by_name = {t["collection"]: t for t in totals}
    # Same assertion counts as Postman/newman for these collections.
    assert by_name["swift-screening (Phase 1)"]["passed"] == 61
    assert by_name["swift-screening (Phase 2)"]["passed"] == 144
    assert by_name["swift-screening (Phase 3)"]["passed"] == 116
    assert all(t["failed"] == 0 and t["stopped"] is None for t in totals)


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_browser_engine_reports_failures(live_server: str, tmp_path: Path) -> None:
    coll = tmp_path / "fail.postman_collection.json"
    coll.write_text(
        json.dumps(
            {
                "info": {"name": "failing"},
                "item": [
                    {
                        "name": "health",
                        "request": {"method": "GET", "url": "{{baseUrl}}/healthz"},
                        "event": [
                            {
                                "listen": "test",
                                "script": {
                                    "exec": [
                                        "pm.test('ok', () => pm.response.to.have.status(200));",
                                        "pm.test('wrong', () => pm.expect(pm.response.json()"
                                        ".status).to.eql('down'));",
                                    ]
                                },
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    proc = _run_engine(live_server, coll)
    assert proc.returncode == 1
    assert 'x wrong: expected "ok" to deeply equal "down"' in proc.stdout
    totals = json.loads(proc.stdout.strip().splitlines()[-1])
    assert totals[0]["passed"] == 1 and totals[0]["failed"] == 1
