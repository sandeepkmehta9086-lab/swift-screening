"""Phase 1 exit gate: ``verify-chain`` passes on 10k screened messages (Agent.md section 4).

Screens 10,000 distinct messages (MT103 / pacs.008, clean / hit / unparseable) into one audit
chain, verifies it through the library and the CLI, replays a message (idempotency must not add a
row), then tampers with one row deep in the chain and checks detection. Run with ``make perf``.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest
from sqlalchemy import func, select

from swift_screening.cli import main
from swift_screening.config.models import AppConfig
from swift_screening.decision.models import Decision
from swift_screening.lists.store import ListStore
from swift_screening.service import ScreeningService
from swift_screening.storage.db import AuditRow, Database
from swift_screening.synth.generator import PartySpec, mt103, pacs008
from tests.conftest import CONFIG

N_MESSAGES = 10_000
LISTED = ["KIM CHOL SONG", "VLADIMIR SERGEYEVICH KORNILOV", "NATALIA IGOREVNA VORONTSOVA"]


def message(i: int) -> tuple[str, str]:
    """A distinct message per i: ("mt"|"mx", body)."""
    if i % 97 == 0:
        return "mt", f"garbage payload {i} that is not a SWIFT message"
    if i % 10 == 0:
        return "mt", mt103(beneficiary=PartySpec(name=LISTED[i % len(LISTED)]), seed=i)
    if i % 7 == 0:
        return "mx", pacs008(seed=i, remittance=f"INVOICE {i}")
    return "mt", mt103(seed=i, remittance=f"INVOICE {i} OFFICE SUPPLIES")


@pytest.mark.perf
@pytest.mark.scenario("I.1")
@pytest.mark.scenario("I.2")
def test_verify_chain_on_10k_screened_messages(
    tmp_path: Path,
    store: ListStore,
    config: AppConfig,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_file = tmp_path / "audit10k.db"
    db = Database(f"sqlite:///{db_file}")
    db.create_all()
    svc = ScreeningService(store, config, db)
    t = config.tenant("t1")
    assert t is not None

    decisions: Counter[str] = Counter()
    for i in range(N_MESSAGES):
        kind, body = message(i)
        r = svc.screen_mx(body, t) if kind == "mx" else svc.screen_mt(body, t)
        decisions[r.decision.value] += 1
        if i % 97 == 0:  # unparseable content is never passed
            assert r.decision != Decision.PASS and "PARSE_FAILED" in r.reason_codes
    # the mix really exercised all decision paths
    assert decisions["PASS"] > 0 and decisions["REVIEW"] > 0 and decisions["BLOCK"] > 0

    ok, bad, n = db.verify_chain()
    assert ok and bad is None and n == N_MESSAGES

    # idempotent re-submission must not add an audit row
    svc.screen_mt(message(1)[1], t)
    with db.session() as s:
        assert s.scalar(select(func.count()).select_from(AuditRow)) == N_MESSAGES

    # the operator command gives the same verdict
    monkeypatch.setenv("SWIFT_SCREENING_DATABASE_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("SWIFT_SCREENING_CONFIG", str(CONFIG))
    monkeypatch.setenv("SWIFT_SCREENING_LIST_STORE", str(tmp_path / "unused-lists"))
    monkeypatch.setenv("SWIFT_SCREENING_LOG_JSON", "false")
    capsys.readouterr()
    assert main(["audit", "verify-chain"]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out == {"ok": True, "rows_checked": N_MESSAGES, "first_bad_seq": None}

    # tampering deep in a long chain is found at the exact row
    target = 7_777
    with db.session() as s:
        row = s.scalars(select(AuditRow).where(AuditRow.seq == target)).one()
        row.payload_json = row.payload_json.replace('"decision"', '"decision_"', 1)
    ok, bad, _ = db.verify_chain()
    assert not ok and bad == target
    assert main(["audit", "verify-chain"]) == 1
    db.engine.dispose()
