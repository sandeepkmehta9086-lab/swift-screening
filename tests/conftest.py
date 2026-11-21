"""Shared fixtures. All watchlists used here are fictional (fixtures/lists)."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
import structlog
from fastapi.testclient import TestClient

from swift_screening.api.app import create_app
from swift_screening.config.models import AppConfig, TenantConfig, hash_api_key, load_config
from swift_screening.lists.model import ListType
from swift_screening.lists.registry import connector_for, refresh_list
from swift_screening.lists.store import ListStore
from swift_screening.service import ScreeningService
from swift_screening.storage.db import Database

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures" / "lists"
CONFIG = ROOT / "config" / "tenants.example.yaml"
TEST_KEY = "test-key-a"
OTHER_KEY = "test-key-b"
PUBLIC_KEY = "test-key-public"
STATELESS_KEY = "test-key-stateless"

os.environ.setdefault("PYTHONIOENCODING", "utf-8")
# Keep test output readable: the service logs one line per screening at INFO.
structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING))


@pytest.fixture(autouse=True)
def _no_leftover_faults() -> Iterator[None]:
    """Phase 3 chaos tests inject faults process-wide; never let one leak into another test."""
    from swift_screening.health.faults import FAULTS

    yield
    FAULTS.clear()


def load_fixture_lists(store: ListStore) -> None:
    refresh_list(
        store,
        connector_for("json", "FIXTURE_SANCTIONS", ListType.SANCTIONS),
        str(FIXTURES / "fixture_sanctions.json"),
    )
    refresh_list(
        store,
        connector_for("json", "FIXTURE_PEP", ListType.PEP),
        str(FIXTURES / "fixture_pep.json"),
    )
    refresh_list(
        store,
        connector_for("csv", "FIXTURE_INTERNAL", ListType.INTERNAL),
        str(FIXTURES / "fixture_internal.csv"),
    )


@pytest.fixture(scope="session")
def session_store(tmp_path_factory: pytest.TempPathFactory) -> ListStore:
    store = ListStore(tmp_path_factory.mktemp("lists"))
    load_fixture_lists(store)
    return store


@pytest.fixture
def store(tmp_path: Path) -> ListStore:
    s = ListStore(tmp_path / "lists")
    load_fixture_lists(s)
    return s


def make_config(**overrides: object) -> AppConfig:
    base = load_config(CONFIG)
    demo = base.tenant("demo")
    assert demo is not None
    tenants = [
        demo.model_copy(
            update={"tenant_id": "t1", "api_key_sha256": [hash_api_key(TEST_KEY)], **overrides}
        ),
        demo.model_copy(update={"tenant_id": "t2", "api_key_sha256": [hash_api_key(OTHER_KEY)]}),
        demo.model_copy(
            update={
                "tenant_id": "pub",
                "public_mode": True,
                "stateless": True,
                "rate_limit_per_minute": 5,
                "api_key_sha256": [hash_api_key(PUBLIC_KEY)],
            }
        ),
        demo.model_copy(
            update={
                "tenant_id": "sl",
                "stateless": True,
                "api_key_sha256": [hash_api_key(STATELESS_KEY)],
            }
        ),
    ]
    return AppConfig(tenants=tenants)


@pytest.fixture(scope="session")
def config() -> AppConfig:
    return make_config()


@pytest.fixture(scope="session")
def tenant(config: AppConfig) -> TenantConfig:
    t = config.tenant("t1")
    assert t is not None
    return t


@pytest.fixture(scope="session")
def service(session_store: ListStore, config: AppConfig) -> ScreeningService:
    """Service without persistence: fast, for matching scenarios."""
    return ScreeningService(session_store, config)


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    d = Database(f"sqlite:///{tmp_path / 'screening.db'}")
    d.create_all()
    yield d
    d.engine.dispose()  # close pooled SQLite connections (avoids ResourceWarning at GC)


@pytest.fixture
def service_db(store: ListStore, config: AppConfig, db: Database) -> ScreeningService:
    return ScreeningService(store, config, db)


@pytest.fixture
def client(service_db: ScreeningService, config: AppConfig) -> Iterator[TestClient]:
    with TestClient(create_app(service_db, config)) as c:
        yield c
    c.app.state.batch.shutdown(wait=True)  # type: ignore[attr-defined]


def auth(key: str = TEST_KEY) -> dict[str, str]:
    return {"X-API-Key": key}


# ---------------------------------------------------------------------------- Phase 2 (AI layer)
AI_KEY = "test-key-ai"
AI_OTHER_KEY = "test-key-ai-other"
WEBHOOK_SECRET = "test-webhook-secret"


def ai_tenant_overrides(**extra: object) -> dict[str, object]:
    """Tenant settings with the whole Phase 2 layer on (tests pick the LLM provider)."""
    from swift_screening.config.models import (
        BatchSettings,
        LLMSettings,
        ScorerSettings,
        SemanticSettings,
    )

    base: dict[str, object] = {
        "llm": LLMSettings(extract=True, explain=True, timeout_ms=2000),
        "semantic": SemanticSettings(enabled=True),
        "scorer": ScorerSettings(mode="shadow"),
        "batch": BatchSettings(
            webhook_secret=WEBHOOK_SECRET,
            webhook_allowed_hosts=["hooks.test"],
            webhook_max_attempts=3,
            webhook_backoff_s=0.0,
        ),
    }
    return {**base, **extra}


def make_ai_config(**extra: object) -> AppConfig:
    """Phase 1 tenants (unchanged) plus an AI tenant "ai" and a second AI tenant "ai2"."""
    cfg = make_config()
    t1 = cfg.tenant("t1")
    assert t1 is not None
    ai = t1.model_copy(
        update={
            "tenant_id": "ai",
            "api_key_sha256": [hash_api_key(AI_KEY)],
            **ai_tenant_overrides(**extra),
        }
    )
    ai2 = ai.model_copy(update={"tenant_id": "ai2", "api_key_sha256": [hash_api_key(AI_OTHER_KEY)]})
    return AppConfig(tenants=[*cfg.tenants, ai, ai2])


@pytest.fixture
def ai_config() -> AppConfig:
    return make_ai_config()


@pytest.fixture
def ai_tenant(ai_config: AppConfig) -> TenantConfig:
    t = ai_config.tenant("ai")
    assert t is not None
    return t
