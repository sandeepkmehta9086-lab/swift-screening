"""Train the precision scorer on synthetic labelled pairs and report its simulated
shadow-mode effect on held-out entries and on the real fixture benchmark.

Usage:
    uv run python tools/train_scorer.py            # train, evaluate, write the model
    uv run python tools/train_scorer.py --check    # evaluate the shipped model only

The model is written to src/swift_screening/matching/models/precision-scorer-v1.json. Shipping
a new model is a governed change (Agent.md section 0.8): review the printed evaluation and
record the approval in the PR.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from swift_screening.config.models import load_config  # noqa: E402
from swift_screening.lists.store import ListStore  # noqa: E402
from swift_screening.matching.index import WatchlistIndex  # noqa: E402
from swift_screening.matching.scorer import DEFAULT_MODEL, load_scorer, train  # noqa: E402
from swift_screening.service import ScreeningService  # noqa: E402
from swift_screening.synth.scorer_data import (  # noqa: E402
    cases,
    fixture_cases,
    shadow_evaluate,
    synthetic_watchlist,
    training_pairs,
)

VERSION = "precision-scorer-v1"
LIST_SEED, TRAIN_SEED, EVAL_SEED = 5, 11, 23
SUPPRESS_BELOW = 0.25  # matches ScorerSettings.suppress_below default


def fixture_index(tmp: str) -> WatchlistIndex:
    from tests.conftest import load_fixture_lists

    store = ListStore(Path(tmp) / "lists")
    load_fixture_lists(store)
    config = load_config(ROOT / "config" / "tenants.example.yaml")
    tenant = config.tenant("demo")
    assert tenant is not None
    service = ScreeningService(store, config)
    versions, _ = service.resolve_versions(tenant)
    return service.index_for(versions)


def main() -> int:
    synth = WatchlistIndex([synthetic_watchlist(LIST_SEED)])
    eval_cases = list(cases(synth, split="eval", seed=EVAL_SEED))
    if "--check" in sys.argv:
        model = load_scorer()
    else:
        train_cases = list(cases(synth, split="train", seed=TRAIN_SEED))
        xs, ys = training_pairs(train_cases)
        print(f"training pairs: {len(ys)} ({sum(ys)} positive, {len(ys) - sum(ys)} negative)")
        model = train(
            xs,
            ys,
            version=VERSION,
            metadata={
                "trained_on": "synthetic watchlist pairs (train split: even entries)",
                "list_seed": LIST_SEED,
                "train_seed": TRAIN_SEED,
                "pairs": len(ys),
                "positives": sum(ys),
            },
        )
    held_out = shadow_evaluate(model, eval_cases, SUPPRESS_BELOW)
    with tempfile.TemporaryDirectory() as tmp:
        fixture = shadow_evaluate(model, list(fixture_cases(fixture_index(tmp))), SUPPRESS_BELOW)
    if "--check" not in sys.argv:
        model.metadata["eval_held_out"] = held_out.as_dict()
        model.metadata["eval_fixture_benchmark"] = fixture.as_dict()
        DEFAULT_MODEL.parent.mkdir(parents=True, exist_ok=True)
        DEFAULT_MODEL.write_text(model.to_json() + "\n", encoding="utf-8")
        print(f"wrote {DEFAULT_MODEL}")
    print("held-out synthetic entries:", json.dumps(held_out.as_dict()))
    print("fixture recall benchmark:  ", json.dumps(fixture.as_dict()))
    for g in [*held_out.lost, *fixture.lost][:20]:
        print("LOST", g)
    ok = (
        held_out.positives_lost == 0
        and fixture.positives_lost == 0
        and held_out.fp_reduction >= 0.30
    )
    print("exit gate (>=30% FP reduction, zero must-hit loss):", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
