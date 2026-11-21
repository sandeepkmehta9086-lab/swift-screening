"""Precision scorer (Agent.md Phase 2, task 4; scenarios G.7, G.8).

A calibrated logistic model over match features: deterministic score and methods, token
coverage, phonetic/transliteration agreement, DOB / country / party-type agreement, list type,
field role and provenance. It is trained offline on synthetic labelled pairs plus analyst
dispositions (``tools/train_scorer.py``) and shipped as a JSON file, so scoring needs no ML
dependency and is fully reproducible from ``version``.

Phase 2 runs it in **shadow mode only**: the score is shown on each hit (``shadow_score``) and
counted in the result's ``ai`` block, but it never changes a decision. If it is ever made
active, it must go through ``adapters.apply_scorer`` (recall-floor guard, G.7).
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

from swift_screening.lists.model import ListType, WatchlistEntry
from swift_screening.matching.engine import RawHit
from swift_screening.matching.normalize import normalize_name
from swift_screening.matching.similarity import MATCH_TOKEN_SIM, token_similarity

MODEL_DIR = Path(__file__).parent / "models"
DEFAULT_MODEL = MODEL_DIR / "precision-scorer-v1.json"

FEATURES = [
    "det_score",
    "m_exact",
    "m_exact_id",
    "m_transliteration",
    "m_reordered",
    "m_partial_tokens",
    "m_initials",
    "m_truncated",
    "m_concatenation",
    "m_semantic",
    "s_free_text_window",
    "s_free_text_rule",
    "s_llm",
    "coverage",
    "query_extra",
    "distinctive",
    "alias",
    "weak_alias",
    "list_pep",
    "list_internal",
    "party_type_agree",
    "country_agree",
    "dob_agree",
    "structured_party",
]


@dataclass(slots=True)
class ScoringContext:
    """Per-message facts that are not on the hit itself."""

    countries_by_field: dict[str, set[str]] = field(default_factory=dict)
    dob: str | None = None

    def countries(self, path: str) -> set[str]:
        return self.countries_by_field.get(_field_key(path), set())


def _field_key(path: str) -> str:
    return path.split("/line")[0].split("#")[0].split("/address")[0]


def _agree(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return 1.0 if a & b else -1.0


def _coverage(query: str, hit: RawHit) -> tuple[float, float]:
    if hit.name is None:
        return 1.0, 0.0
    q = [t for t in normalize_name(query).core if not t.initial]
    e = [t for t in hit.name.norm.core if not t.initial]
    if not q or not e:
        return 0.0, 0.0
    matched_e = sum(
        1 for et in e if any(token_similarity(qt, et)[0] >= MATCH_TOKEN_SIM for qt in q)
    )
    extra_q = sum(
        1 for qt in q if not any(token_similarity(qt, et)[0] >= MATCH_TOKEN_SIM for et in e)
    )
    return matched_e / len(e), extra_q / len(q)


def features(hit: RawHit, entry: WatchlistEntry, ctx: ScoringContext | None = None) -> list[float]:
    ctx = ctx or ScoringContext()
    m, s = hit.methods, hit.sources
    coverage, extra = _coverage(hit.matched_input, hit)
    distinctive = (hit.name.distinctive_tokens if hit.name else 3) / 5.0
    kind = hit.name.kind if hit.name else "identifier"
    pt = hit.subject.party_type
    party_agree = 0.0
    if pt in {"individual", "organisation"} and entry.entry_type in {"individual", "organisation"}:
        party_agree = 1.0 if pt == entry.entry_type else -1.0
    entry_countries = {c.upper() for c in (*entry.countries, *entry.nationalities)}
    dob = 0.0
    if ctx.dob and entry.dates_of_birth:
        year = ctx.dob[:4]
        dob = 1.0 if any(d[:4] == year for d in entry.dates_of_birth) else -1.0
    return [
        hit.score,
        float("exact" in m),
        float("exact_id" in m),
        float("transliteration" in m),
        float("reordered" in m),
        float("partial_tokens" in m),
        float("initials" in m),
        float("truncated" in m),
        float("concatenation" in m),
        float(bool({"semantic", "acronym"} & m)),
        float("free_text_window" in s),
        float("free_text_rule" in s),
        float("llm_ner" in s),
        coverage,
        extra,
        min(distinctive, 1.0),
        float(kind == "alias"),
        float(kind == "weak_alias"),
        float(entry.list_type == ListType.PEP),
        float(entry.list_type == ListType.INTERNAL),
        party_agree,
        _agree(ctx.countries(hit.subject.path), entry_countries),
        dob,
        float(hit.subject.origin == "structured"),
    ]


def _sigmoid(z: float) -> float:
    if z < -35:
        return 0.0
    if z > 35:
        return 1.0
    return 1.0 / (1.0 + math.exp(-z))


def isotonic_fit(xs: Sequence[float], ys: Sequence[float]) -> list[tuple[float, float]]:
    """Pool-adjacent-violators: monotone step function as (x_upper, y) blocks."""
    pairs = sorted(zip(xs, ys, strict=True))
    blocks: list[list[float]] = []  # [sum_y, count, x_max]
    for x, y in pairs:
        blocks.append([y, 1.0, x])
        while len(blocks) > 1 and blocks[-2][0] / blocks[-2][1] >= blocks[-1][0] / blocks[-1][1]:
            sy, n, xm = blocks.pop()
            blocks[-1][0] += sy
            blocks[-1][1] += n
            blocks[-1][2] = xm
    return [(b[2], b[0] / b[1]) for b in blocks]


def isotonic_apply(table: Sequence[Sequence[float]], x: float) -> float:
    if not table:
        return x
    for upper, y in table:
        if x <= upper:
            return float(y)
    return float(table[-1][1])


@dataclass
class PrecisionScorer:
    """Calibrated logistic regression. ``score`` returns P(true match) per hit."""

    version: str
    weights: list[float]
    bias: float
    calibration: list[tuple[float, float]] = field(default_factory=list)
    feature_names: list[str] = field(default_factory=lambda: list(FEATURES))
    metadata: dict[str, Any] = field(default_factory=dict)

    def raw(self, x: Sequence[float]) -> float:
        return _sigmoid(self.bias + sum(w * v for w, v in zip(self.weights, x, strict=True)))

    def probability(self, x: Sequence[float]) -> float:
        return isotonic_apply(self.calibration, self.raw(x))

    def score(
        self,
        hits: Sequence[RawHit],
        entries: Sequence[WatchlistEntry],
        ctx: ScoringContext | None = None,
    ) -> list[float]:
        return [round(self.probability(features(h, entries[h.entry_idx], ctx)), 4) for h in hits]

    # ------------------------------------------------------------------ persistence
    def to_json(self) -> str:
        return json.dumps(
            {
                "version": self.version,
                "features": self.feature_names,
                "weights": [round(w, 6) for w in self.weights],
                "bias": round(self.bias, 6),
                "calibration": [[round(a, 6), round(b, 6)] for a, b in self.calibration],
                "metadata": self.metadata,
            },
            indent=1,
        )

    @classmethod
    def from_json(cls, text: str) -> PrecisionScorer:
        d = json.loads(text)
        if d["features"] != FEATURES:
            raise ValueError("scorer feature set does not match this engine version")
        return cls(
            d["version"],
            [float(w) for w in d["weights"]],
            float(d["bias"]),
            [(float(a), float(b)) for a, b in d.get("calibration", [])],
            list(d["features"]),
            d.get("metadata", {}),
        )


@cache
def load_scorer(path: str | None = None) -> PrecisionScorer:
    return PrecisionScorer.from_json(Path(path or DEFAULT_MODEL).read_text(encoding="utf-8"))


def train(
    xs: Sequence[Sequence[float]],
    ys: Sequence[int],
    *,
    version: str,
    epochs: int = 400,
    lr: float = 0.3,
    l2: float = 1e-3,
    metadata: dict[str, Any] | None = None,
) -> PrecisionScorer:
    """Full-batch gradient descent with class balancing, then isotonic calibration.
    Deterministic for a given input order (no randomness)."""
    n_feat = len(FEATURES)
    w = [0.0] * n_feat
    b = 0.0
    pos = sum(ys) or 1
    neg = (len(ys) - sum(ys)) or 1
    cw = {1: len(ys) / (2 * pos), 0: len(ys) / (2 * neg)}
    n = len(ys) or 1
    for _ in range(epochs):
        gw = [0.0] * n_feat
        gb = 0.0
        for x, y in zip(xs, ys, strict=True):
            p = _sigmoid(b + sum(wi * xi for wi, xi in zip(w, x, strict=True)))
            err = (p - y) * cw[y]
            gb += err
            for i, xi in enumerate(x):
                gw[i] += err * xi
        b -= lr * gb / n
        w = [wi - lr * (g / n + l2 * wi) for wi, g in zip(w, gw, strict=True)]
    model = PrecisionScorer(version, w, b, metadata=dict(metadata or {}))
    raws = [model.raw(x) for x in xs]
    model.calibration = isotonic_fit(raws, [float(y) for y in ys])
    return model
