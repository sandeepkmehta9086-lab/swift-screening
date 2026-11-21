"""K.1 at full size: a 10,000-message batch completes with per-item results (opt-in perf)."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from swift_screening.batch import BatchItem, BatchProcessor
from swift_screening.config.models import AppConfig
from swift_screening.lists.store import ListStore
from swift_screening.service import ScreeningService
from swift_screening.storage.db import Database
from swift_screening.synth.generator import PartySpec, mt103

N = 10_000


@pytest.mark.perf
@pytest.mark.scenario("K.1")
def test_batch_of_10k_messages(tmp_path: Path, session_store: ListStore, config: AppConfig) -> None:
    db = Database(f"sqlite:///{tmp_path / 'batch.db'}")
    db.create_all()
    svc = ScreeningService(session_store, config, db)
    tenant = config.tenant("t1")
    assert tenant is not None
    items = [
        BatchItem(
            "MT",
            mt103(beneficiary=PartySpec(name="KIM CHOL SONG"), seed=i)
            if i % 100 == 0
            else mt103(seed=i),
            ref=str(i),
        )
        for i in range(N)
    ]
    proc = BatchProcessor(svc, workers=1)
    t0 = time.perf_counter()
    job_id = proc.submit(tenant, items)
    proc.wait(job_id, timeout=3600)
    elapsed = time.perf_counter() - t0
    job = proc.status(tenant, job_id, limit=N)
    assert job is not None and job["state"] == "completed" and job["processed"] == N
    assert len(job["items"]) == N and job["counts"].get("BLOCK") == N // 100
    print(f"\n10k batch: {elapsed:.1f}s ({N / elapsed:.0f} msg/s)")
    ok, _, rows = db.verify_chain()
    assert ok and rows >= N
    proc.shutdown()
    db.engine.dispose()
