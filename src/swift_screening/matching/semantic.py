"""Semantic candidate generation (Agent.md Phase 2, task 3; scenarios C.23, C.24, G.6).

Adds candidates the fuzzy layer cannot see because the *words* differ, not the spelling:
translated organisation names ("Zarkhov Promyshlennyy Kholding" <-> "Zarkhov Industrial
Holdings") and acronyms of listed organisations ("ZIH").

Design:
* ``Embedder`` / ``VectorIndex`` are interfaces. The shipped ``ConceptEmbedder`` is a sparse,
  deterministic, dependency-free embedding: translation-equivalent words collapse to one
  concept, other words contribute their canonical form plus character trigrams. A dense
  multilingual model (sentence-transformers) and pgvector/Qdrant can be plugged in behind the
  same interfaces without changing callers.
* Semantic hits are *additive* and land exactly on the review threshold: they can open a
  REVIEW, never an automatic BLOCK, and never remove or lower a deterministic hit.
* A candidate must share at least one distinctive (non-generic) concept with the query, so
  "Global Industrial Holdings" does not reach "Zarkhov Industrial Holdings".
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from swift_screening.extraction.subjects import Subject
from swift_screening.matching.engine import CRAFT_TYPES, RawHit
from swift_screening.matching.index import WatchlistIndex
from swift_screening.matching.normalize import normalize_name

EMBEDDER_VERSION = "concept-sparse-v1"
MAX_POSTINGS = 5000  # words more common than this are not used for retrieval
GENERIC_WEIGHT = 0.5
TRIGRAM_WEIGHT = 0.6

# Translation equivalents -> concept. Keys are stems matched as prefixes of ASCII-transliterated
# tokens (Russian, Persian/Arabic romanisations, German, French, Spanish). Kept deliberately
# small and reviewable: every entry widens recall only, it never suppresses a hit.
GLOSSARY: dict[str, str] = {
    # banking / finance
    "bank": "bank",
    "banca": "bank",
    "banco": "bank",
    "banque": "bank",
    "bonyad": "foundation",
    "kommerch": "commercial",
    "commerc": "commercial",
    "tejarat": "commercial",
    "handels": "trade",
    "torgov": "trade",
    "trading": "trade",
    "trade": "trade",
    "tijara": "trade",
    "tejari": "trade",
    "vneshtorg": "foreigntrade",
    "invest": "investment",
    "sarmayeh": "investment",
    "strakhov": "insurance",
    "insur": "insurance",
    "bimeh": "insurance",
    "kredit": "credit",
    "credit": "credit",
    "exchang": "exchange",
    "sarrafi": "exchange",
    # organisation words
    "kholding": "holding",
    "holding": "holding",
    "gruppa": "group",
    "group": "group",
    "kompani": "company",
    "company": "company",
    "sherkat": "company",
    "obshchestv": "company",
    "korporats": "corporation",
    "corporat": "corporation",
    # sectors
    "promyshlenn": "industrial",
    "industri": "industrial",
    "sanaye": "industrial",
    "mashinostro": "machinery",
    "machiner": "machinery",
    "tochn": "precision",
    "precis": "precision",
    "neft": "oil",
    "oil": "oil",
    "petrol": "oil",
    "naft": "oil",
    "petrokhim": "petrochemical",
    "petrochem": "petrochemical",
    "gazov": "gas",
    "gaz": "gas",
    "sudokhod": "shipping",
    "shipping": "shipping",
    "kashtirani": "shipping",
    "morsk": "maritime",
    "maritim": "maritime",
    "darya": "maritime",
    "eksport": "export",
    "export": "export",
    "import": "import",
    "stroit": "construction",
    "construct": "construction",
    "energ": "energy",
    "khimich": "chemical",
    "chemic": "chemical",
    "metallurg": "metallurgy",
    "steel": "steel",
    "stal": "steel",
    # descriptors
    "mezhdunarod": "international",
    "internation": "international",
    "beynolmelal": "international",
    "natsional": "national",
    "nation": "national",
    "melli": "national",
    "gosudarstv": "state",
    "dolat": "state",
    "federal": "federal",
    "vneshn": "foreign",
    "foreign": "foreign",
    "kharej": "foreign",
    "razvit": "development",
    "develop": "development",
    "tose": "development",
    "obedinenn": "united",
    "united": "united",
    "zoloto": "gold",
    "zolot": "gold",
    "golden": "gold",
    "gold": "gold",
    "zvezd": "star",
    "star": "star",
    "setareh": "star",
    "severn": "north",
    "north": "north",
    "yuzhn": "south",
    "south": "south",
    "vostoch": "east",
    "east": "east",
    "zapadn": "west",
    "west": "west",
    # places
    "moskv": "moscow",
    "moskov": "moscow",
    "moscow": "moscow",
    "tegeran": "tehran",
    "tehran": "tehran",
    "teheran": "tehran",
    "peterburg": "petersburg",
    "petersburg": "petersburg",
    "krym": "crimea",
    "crime": "crimea",
    "kavkaz": "caucasus",
    "caucas": "caucasus",
}
_STEMS = sorted(GLOSSARY, key=len, reverse=True)
CONCEPT_GENERIC = {
    "bank",
    "commercial",
    "trade",
    "investment",
    "insurance",
    "credit",
    "exchange",
    "holding",
    "group",
    "company",
    "corporation",
    "industrial",
    "international",
    "national",
    "state",
    "foreign",
    "development",
    "united",
    "foundation",
    "export",
    "import",
    "construction",
    "energy",
    "machinery",
    "precision",
    "shipping",
    "maritime",
    "oil",
    "gas",
    "chemical",
    "petrochemical",
    "metallurgy",
    "steel",
    "federal",
    "foreigntrade",
}
ACRONYM_RE = re.compile(r"^(?:[A-Z]\.?){3,6}$")


def concept(token: str) -> str | None:
    for stem in _STEMS:
        if token == stem or (len(stem) >= 4 and token.startswith(stem)):
            return GLOSSARY[stem]
    return None


Vector = dict[str, float]


@runtime_checkable
class Embedder(Protocol):
    version: str

    def embed(self, text: str) -> tuple[Vector, set[str]]:
        """(L2-normalised sparse vector, distinctive word features used for retrieval)."""
        ...


@runtime_checkable
class VectorIndex(Protocol):
    def add(self, key: int, vector: Vector, words: set[str]) -> None: ...

    def search(self, vector: Vector, words: set[str], k: int) -> list[tuple[int, float]]: ...


class ConceptEmbedder:
    version = EMBEDDER_VERSION

    def embed(self, text: str) -> tuple[Vector, set[str]]:
        norm = normalize_name(text)
        vec: dict[str, float] = defaultdict(float)
        distinctive: set[str] = set()
        for t in norm.tokens:
            if t.kind in {"legal", "stop", "honorific"} or len(t.text) < 2:
                continue
            c = concept(t.text) or concept(t.canon)
            if c is not None:
                weight = GENERIC_WEIGHT if c in CONCEPT_GENERIC else 1.0
                vec[f"w:{c}"] += weight
                if c not in CONCEPT_GENERIC:
                    distinctive.add(f"w:{c}")
                continue
            weight = GENERIC_WEIGHT if t.generic else 1.0
            vec[f"w:{t.canon}"] += weight
            if not t.generic and t.kind == "core":
                distinctive.add(f"w:{t.canon}")
            padded = f"#{t.canon}#"
            grams = [padded[i : i + 3] for i in range(len(padded) - 2)]
            for g in grams:
                vec[f"g:{g}"] += TRIGRAM_WEIGHT * weight / math.sqrt(len(grams))
        n = math.sqrt(sum(v * v for v in vec.values()))
        return ({k: v / n for k, v in vec.items()} if n else {}), distinctive


class InMemoryVectorIndex:
    """Sparse inverted index: retrieval by shared distinctive words, exact cosine re-rank."""

    def __init__(self) -> None:
        self.vectors: dict[int, Vector] = {}
        self.postings: dict[str, list[int]] = defaultdict(list)

    def add(self, key: int, vector: Vector, words: set[str]) -> None:
        self.vectors[key] = vector
        for w in words:
            self.postings[w].append(key)

    def search(self, vector: Vector, words: set[str], k: int) -> list[tuple[int, float]]:
        candidates: set[int] = set()
        for w in words:
            plist = self.postings.get(w, ())
            if len(plist) <= MAX_POSTINGS:
                candidates.update(plist)
        scored = []
        for key in candidates:
            other = self.vectors[key]
            small, big = (vector, other) if len(vector) <= len(other) else (other, vector)
            scored.append((key, sum(v * big.get(f, 0.0) for f, v in small.items())))
        scored.sort(key=lambda kv: -kv[1])
        return scored[:k]


def acronym(text: str) -> str | None:
    """Initials of the content words of an organisation name ("Zarkhov Industrial Holdings
    LLC" -> "zih"); None when fewer than 3 words."""
    words = []
    for raw in re.split(r"[\s\-]+", text):
        toks = normalize_name(raw).tokens
        if not toks or toks[0].kind in {"stop", "honorific"} or toks[0].text in LEGAL_SUFFIXES:
            continue
        words.append(toks[0].text)
    return "".join(w[0] for w in words) if len(words) >= 3 else None


LEGAL_SUFFIXES = frozenset(
    {
        "llc",
        "ltd",
        "jsc",
        "pjsc",
        "ojsc",
        "cjsc",
        "ooo",
        "zao",
        "oao",
        "pao",
        "fze",
        "fzco",
        "co",
        "inc",
        "corp",
        "sa",
        "ag",
        "gmbh",
        "plc",
        "llp",
        "lp",
        "bv",
        "nv",
        "spa",
        "srl",
        "as",
        "ab",
        "oy",
    }
)


@dataclass(slots=True)
class SemanticMatch:
    name_idx: int
    similarity: float
    method: str  # semantic | acronym


class SemanticIndex:
    """Embeddings of every (non-weak, non-craft) list name of one WatchlistIndex."""

    def __init__(
        self,
        index: WatchlistIndex,
        embedder: Embedder | None = None,
        vectors: VectorIndex | None = None,
    ) -> None:
        self.index = index
        self.embedder = embedder or ConceptEmbedder()
        self.vectors = vectors or InMemoryVectorIndex()
        self.acronyms: dict[str, list[int]] = defaultdict(list)
        seen: set[tuple[int, str]] = set()
        for nidx, iname in enumerate(index.names):
            entry = index.entries[iname.entry_idx]
            if iname.kind == "weak_alias" or entry.entry_type in CRAFT_TYPES:
                continue
            if (iname.entry_idx, iname.raw) in seen:
                continue  # one vector per raw name (variants share it)
            seen.add((iname.entry_idx, iname.raw))
            vec, words = self.embedder.embed(iname.raw)
            if vec:
                self.vectors.add(nidx, vec, words)
            is_org = entry.entry_type in {"organisation", "unknown"}
            if is_org and (ac := acronym(iname.raw)) is not None:
                self.acronyms[ac].append(nidx)

    @property
    def version(self) -> str:
        return self.embedder.version

    def search(
        self, text: str, *, min_similarity: float, top_k: int, acronyms: bool
    ) -> list[SemanticMatch]:
        out: list[SemanticMatch] = []
        vec, words = self.embedder.embed(text)
        if vec and words:
            for nidx, sim in self.vectors.search(vec, words, top_k):
                if sim >= min_similarity:
                    out.append(SemanticMatch(nidx, sim, "semantic"))
        if acronyms:
            # Whole-field acronym only ("ZIH", "Z.I.H."), never a short word inside a name.
            core = " ".join(
                w for w in text.split() if normalize_name(w).tokens and not _is_legal(w)
            )
            if ACRONYM_RE.match(core.replace(" ", "")):
                key = core.replace(".", "").replace(" ", "").lower()
                out += [SemanticMatch(n, 1.0, "acronym") for n in self.acronyms.get(key, ())]
        return out


def _is_legal(word: str) -> bool:
    return word.strip(".,").lower() in LEGAL_SUFFIXES


def semantic_hits(
    sem: SemanticIndex,
    subjects: list[Subject],
    *,
    floor: float,
    min_similarity: float,
    top_k: int,
    acronyms: bool,
) -> list[RawHit]:
    """Semantic candidates for name subjects, scored exactly at the review floor."""
    out: list[RawHit] = []
    seen: set[tuple[str, str]] = set()
    for s in subjects:
        if s.kind != "name" or (s.value, s.path) in seen or len(s.value) > 200:
            continue
        seen.add((s.value, s.path))
        for m in sem.search(s.value, min_similarity=min_similarity, top_k=top_k, acronyms=acronyms):
            iname = sem.index.names[m.name_idx]
            out.append(
                RawHit(
                    s,
                    iname.entry_idx,
                    iname,
                    floor,
                    {m.method},
                    {"semantic"},
                    s.value,
                )
            )
    return out
