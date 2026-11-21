"""Contract tests: the running API conforms to the checked-in ``openapi/openapi.yaml``.

schemathesis generates requests from the *checked-in* spec (not the live one, so drift between
code and published contract fails here) and runs them against the in-process app, with and
without a valid API key. Every response must be documented: status code, content type, headers
and body schema; no request may cause a server error.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import schemathesis
from hypothesis import HealthCheck, settings
from schemathesis.checks import not_a_server_error
from schemathesis.specs.openapi.checks import (
    content_type_conformance,
    response_headers_conformance,
    response_schema_conformance,
    status_code_conformance,
)

from swift_screening.api.app import create_app
from swift_screening.config.models import AppConfig
from swift_screening.service import ScreeningService
from tests.conftest import TEST_KEY

SPEC = Path(__file__).resolve().parents[2] / "openapi" / "openapi.yaml"
CHECKS = [
    not_a_server_error,
    status_code_conformance,
    content_type_conformance,
    response_headers_conformance,
    response_schema_conformance,
]


@pytest.fixture
def api_schema(store: Any, config: AppConfig, db: Any) -> Iterator[Any]:
    # A generous rate limit so the run exercises the endpoints, not only the 429 path
    # (429 itself is covered by tests/integration/test_api.py::H.2 and still documented).
    tenants = [t.model_copy(update={"rate_limit_per_minute": 1_000_000}) for t in config.tenants]
    cfg = config.model_copy(update={"tenants": tenants})
    loaded = schemathesis.openapi.from_path(SPEC)
    # With a database, so the Phase 2 routes (alerts, feedback, batch jobs) are exercised
    # instead of answering 503.
    loaded.app = create_app(ScreeningService(store, cfg, db), cfg)
    yield loaded
    # Generated batch requests start background jobs: drain them before the DB is disposed.
    loaded.app.state.batch.shutdown(wait=True)


schema = schemathesis.pytest.from_fixture("api_schema")


@schema.parametrize()
@settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
def test_api_conforms_to_spec_authenticated(case: Any) -> None:
    case.call_and_validate(headers={"x-api-key": TEST_KEY}, checks=CHECKS)


@schema.parametrize()
@settings(
    max_examples=10,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
def test_api_conforms_to_spec_with_generated_credentials(case: Any) -> None:
    """Whatever the generated headers are (missing / wrong key), responses stay documented."""
    case.call_and_validate(checks=CHECKS)
