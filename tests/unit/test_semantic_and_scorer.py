"""Semantic matcher (C.23, C.24, G.6) and precision scorer (G.7, G.8) units."""

from __future__ import annotations

import json
import math

import pytest

from swift_screening.adapters import apply_scorer
from swift_screening.extraction.subjects import Subject
from swift_screening.interfaces import Scorer
from swift_screening.lists.model import ListSnapshot, ListType, WatchlistEntry, content_hash
from swift_screening.matching.engine import RawHit
from swift_screening.matching.index import WatchlistIndex
from swift_screening.matching.scorer import (
    FEATURES,
    PrecisionScorer,
    ScoringContext,
    features,
    isotonic_apply,
    isotonic_fit,
    load_scorer,
    train,
)
from swift_screening.matching.semantic import (
    ConceptEmbedder,
    Embedder,
    InMemoryVectorIndex,
    SemanticIndex,
    VectorIndex,
    acronym,
    concept,
    semantic_hits,
)


def _cos(a: str, b: str) -> float:
    e = ConceptEmbedder()
    va, _ = e.embed(a)
    vb, _ = e.embed(b)
    return sum(v * vb.get(k, 0.0) for k, v in va.items())


@pytest.fixture(scope="module")
def index() -> WatchlistIndex:
    entries = [
        WatchlistEntry(
            list_id="L",
            entry_id="O1",
            entry_type="organisation",
            name="Zarkhov Industrial Holdings LLC",
        ),
        WatchlistEntry(
            list_id="L", entry_id="O2", entry_type="organisation", name="Zyxtrade Bank of Tehran"
        ),
        WatchlistEntry(
            list_id="L",
            entry_id="O3",
            entry_type="organisation",
            name="Golden Crescent General Trading FZE",
        ),
        WatchlistEntry(
            list_id="L",
            entry_id="P1",
            entry_type="individual",
            name="Kim Chol Song",
            dates_of_birth=["1970-01-01"],
            nationalities=["KP"],
        ),
        WatchlistEntry(list_id="L", entry_id="V1", entry_type="vessel", name="Meridian Star"),
    ]
    snap = ListSnapshot(
        list_id="L",
        list_type=ListType.SANCTIONS,
        source="t",
        content_hash=content_hash(entries),
        entries=entries,
    )
    return WatchlistIndex([snap])


# --------------------------------------------------------------------------- semantic
def test_interfaces() -> None:
    assert isinstance(ConceptEmbedder(), Embedder)
    assert isinstance(InMemoryVectorIndex(), VectorIndex)


@pytest.mark.parametrize(
    "token,expected",
    [
        ("promyshlennyy", "industrial"),
        ("kholding", "holding"),
        ("moskvy", "moscow"),
        ("tegerana", "tehran"),
        ("zarkhov", None),
    ],
)
def test_glossary_concepts(token: str, expected: str | None) -> None:
    assert concept(token) == expected


@pytest.mark.scenario("C.23")
@pytest.mark.parametrize(
    "query,listed",
    [
        ("Zarkhov Promyshlennyy Kholding", "Zarkhov Industrial Holdings LLC"),
        ("ООО Зархов Промышленный Холдинг", "Zarkhov Industrial Holdings LLC"),
        ("Bank Zyxtrade Tegerana", "Zyxtrade Bank of Tehran"),
    ],
)
def test_translations_are_close(query: str, listed: str) -> None:
    assert _cos(query, listed) >= 0.9


@pytest.mark.parametrize(
    "query,listed",
    [
        ("Global Industrial Holdings", "Zarkhov Industrial Holdings LLC"),  # generic words only
        ("Moscow Commercial Bank", "Sanctum Commercial Bank PJSC"),
        ("John Smith", "Kim Chol Song"),
    ],
)
def test_decoys_stay_far(query: str, listed: str) -> None:
    assert _cos(query, listed) < 0.5


def test_embedding_is_normalised_and_deterministic() -> None:
    v1, w1 = ConceptEmbedder().embed("Zarkhov Industrial Holdings")
    v2, w2 = ConceptEmbedder().embed("Zarkhov Industrial Holdings")
    assert v1 == v2 and w1 == w2
    assert math.isclose(math.sqrt(sum(x * x for x in v1.values())), 1.0)
    assert ConceptEmbedder().embed("") == ({}, set())


@pytest.mark.scenario("C.24")
def test_acronyms() -> None:
    assert acronym("Zarkhov Industrial Holdings LLC") == "zih"
    assert acronym("Golden Crescent General Trading FZE") == "gcgt"
    assert acronym("Kim Song") is None


@pytest.mark.scenario("G.6")
def test_semantic_index_search(index: WatchlistIndex) -> None:
    sem = SemanticIndex(index)
    found = sem.search("Zarkhov Promyshlennyy Kholding", min_similarity=0.8, top_k=3, acronyms=True)
    assert [index.entries[index.names[m.name_idx].entry_idx].entry_id for m in found] == ["O1"]
    ac = sem.search("GCGT", min_similarity=0.8, top_k=3, acronyms=True)
    assert ac and ac[0].method == "acronym"
    assert sem.search("GCGT", min_similarity=0.8, top_k=3, acronyms=False) == []
    # acronym only for a whole-field acronym, never for a short word inside a name
    assert sem.search("Gcgt Supplies", min_similarity=0.8, top_k=3, acronyms=True) == []
    # craft names are never semantic candidates (only matched in vessel context)
    assert sem.search("Meridian Star", min_similarity=0.5, top_k=5, acronyms=True) == []


def test_semantic_hits_land_on_the_floor(index: WatchlistIndex) -> None:
    sem = SemanticIndex(index)
    subjects = [
        Subject("name", "Zarkhov Promyshlennyy Kholding", "MX:Cdtr"),
        Subject("name", "Zarkhov Promyshlennyy Kholding", "MX:Cdtr"),  # duplicate: once
        Subject("text", "Zarkhov Promyshlennyy Kholding", "MX:Ustrd"),  # text: not searched
    ]
    hits = semantic_hits(sem, subjects, floor=0.82, min_similarity=0.8, top_k=3, acronyms=True)
    assert len(hits) == 1
    h = hits[0]
    assert h.score == 0.82 and h.sources == {"semantic"} and h.methods == {"semantic"}


# --------------------------------------------------------------------------- scorer
def _hit(index: WatchlistIndex, entry_id: str, value: str, score: float = 0.9, **kw) -> RawHit:  # type: ignore[no-untyped-def]
    eidx = next(i for i, e in enumerate(index.entries) if e.entry_id == entry_id)
    iname = next(n for n in index.names if n.entry_idx == eidx)
    s = Subject("name", value, "ENTITY:name", party_type=kw.pop("party_type", "unknown"))
    return RawHit(s, eidx, iname, score, kw.pop("methods", {"exact"}), {"fuzzy"}, value)


def test_feature_vector_shape_and_context(index: WatchlistIndex) -> None:
    h = _hit(index, "P1", "Kim Chol Song", 1.0, party_type="individual")
    e = index.entries[h.entry_idx]
    base = features(h, e)
    assert len(base) == len(FEATURES)
    f = dict(zip(FEATURES, base, strict=True))
    assert f["coverage"] == 1.0 and f["m_exact"] == 1.0 and f["party_type_agree"] == 1.0
    assert f["dob_agree"] == 0.0 and f["country_agree"] == 0.0
    bad = dict(
        zip(
            FEATURES,
            features(h, e, ScoringContext({"ENTITY:name": {"FR"}}, "1990-02-02")),
            strict=True,
        )
    )
    assert bad["dob_agree"] == -1.0 and bad["country_agree"] == -1.0
    good = dict(
        zip(
            FEATURES,
            features(h, e, ScoringContext({"ENTITY:name": {"KP"}}, "1970-05-05")),
            strict=True,
        )
    )
    assert good["dob_agree"] == 1.0 and good["country_agree"] == 1.0


def test_isotonic_is_monotone() -> None:
    table = isotonic_fit([0.1, 0.2, 0.3, 0.4, 0.5, 0.6], [0, 1, 0, 1, 1, 1])
    ys = [y for _, y in table]
    assert ys == sorted(ys)
    assert isotonic_apply(table, 0.05) <= isotonic_apply(table, 0.55)
    assert isotonic_apply([], 0.3) == 0.3


def test_training_is_deterministic_and_learns() -> None:
    n = len(FEATURES)
    pos = [[1.0] * n for _ in range(20)]
    neg = [[0.0] * n for _ in range(20)]
    a = train(pos + neg, [1] * 20 + [0] * 20, version="t", epochs=50)
    b = train(pos + neg, [1] * 20 + [0] * 20, version="t", epochs=50)
    assert a.weights == b.weights
    assert a.probability(pos[0]) > a.probability(neg[0])


def test_json_roundtrip_and_feature_guard() -> None:
    m = train([[0.0] * len(FEATURES), [1.0] * len(FEATURES)], [0, 1], version="t", epochs=5)
    again = PrecisionScorer.from_json(m.to_json())
    assert again.version == "t" and len(again.weights) == len(FEATURES)
    bad = json.loads(m.to_json())
    bad["features"] = bad["features"][:-1]
    with pytest.raises(ValueError):
        PrecisionScorer.from_json(json.dumps(bad))


def test_shipped_model_loads_and_records_its_evaluation() -> None:
    m = load_scorer()
    assert isinstance(m, Scorer)
    assert m.version == "precision-scorer-v1" and m.feature_names == FEATURES
    ev = m.metadata["eval_held_out"]
    assert ev["must_hit_lost"] == 0 and ev["fp_reduction"] >= 0.30
    assert m.metadata["eval_fixture_benchmark"]["must_hit_lost"] == 0


def test_shipped_model_discounts_namesakes(index: WatchlistIndex) -> None:
    m = load_scorer()
    h = _hit(index, "P1", "Kim Chol Song", 1.0, party_type="individual")
    same = m.score([h], index.entries, ScoringContext({"ENTITY:name": {"KP"}}, "1970-01-01"))[0]
    other = m.score([h], index.entries, ScoringContext({"ENTITY:name": {"FR"}}, "1991-01-01"))[0]
    nocontext = m.score([h], index.entries)[0]
    assert other < 0.25 <= nocontext and other < same


@pytest.mark.scenario("G.7")
@pytest.mark.parametrize("bad_score", [0.0, -5.0, 0.5])
def test_active_scorer_can_never_push_below_the_floor(
    index: WatchlistIndex, bad_score: float
) -> None:
    class Adversarial:
        version = "adv"

        def score(self, hits, entries):  # type: ignore[no-untyped-def]
            return [bad_score] * len(hits)

    protected = _hit(index, "P1", "Kim Chol Song", 0.9)
    below = _hit(index, "O1", "x", 0.5)
    out = apply_scorer([protected, below], index.entries, Adversarial(), 0.82)
    assert out[0].score >= 0.82  # recall floor enforced
    assert out[1].score == max(0.0, min(1.0, bad_score))


@pytest.mark.scenario("G.8")
def test_failing_or_wrong_length_scorer_is_ignored(index: WatchlistIndex) -> None:
    class Broken:
        version = "x"

        def score(self, hits, entries):  # type: ignore[no-untyped-def]
            raise RuntimeError("model server down")

    class Short:
        version = "y"

        def score(self, hits, entries):  # type: ignore[no-untyped-def]
            return []

    h = _hit(index, "P1", "Kim Chol Song", 0.93)
    assert apply_scorer([h], index.entries, Broken(), 0.82)[0].score == 0.93
    assert apply_scorer([h], index.entries, Short(), 0.82)[0].score == 0.93
