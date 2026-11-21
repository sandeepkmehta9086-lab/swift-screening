"""Synthetic labelled pairs for the precision scorer, and the shadow-mode evaluation.

The deterministic layer is tuned for recall, so its false positives are mostly *namesakes*:
the right name on the wrong person. The scorer's job is to rank those using context the name
matcher ignores (DOB, nationality / country, party type, how the name matched). Training data
therefore comes from a generated synthetic watchlist of invented people and companies with
DOBs and countries:

* positives  every entry name x obfuscation (C.*) x field, with the entry's own or an unrelated
             country (sanctioned parties use foreign addresses), and entity requests with a
             matching or missing DOB -> label 1 on the target entry;
* namesakes  entity requests with the same (or obfuscated) name but a conflicting DOB and
             country -> label 0;
* negatives  invented names (mostly no hits) -> label 0.

Entries are split by position (train = even, eval = odd), so evaluation uses unseen entries
and a different seed. ``fixture_cases`` replays the recall benchmark on the real fixture lists
to check that the scorer would not suppress any must-hit positive there either.
"""

from __future__ import annotations

import random
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from swift_screening.cpm.models import CanonicalPayment
from swift_screening.extraction.subjects import Subject, extract_subjects
from swift_screening.lists.model import ListSnapshot, ListType, WatchlistEntry, content_hash
from swift_screening.matching.engine import Matcher, RawHit
from swift_screening.matching.index import WatchlistIndex
from swift_screening.matching.scorer import features
from swift_screening.parsing.mt.parser import parse_mt
from swift_screening.parsing.mx.parser import parse_mx
from swift_screening.service import EntityRequest, entity_subjects, scoring_context
from swift_screening.synth.benchmark import _fields, applicable
from swift_screening.synth.generator import PartySpec, fake_company, fake_name, mt103
from swift_screening.synth.obfuscate import OBFUSCATIONS

FIELDS = {"MT:59", "MT:50K", "MT:70", "MX:Cdtr", "MX:Ustrd"}
COUNTRIES = ["RU", "IR", "SY", "YE", "AE", "TR", "CN", "VE", "BY", "LB", "PK", "GB", "DE", "FR"]
ORG_WORDS = [
    "Industrial Holdings",
    "Shipping",
    "Petrochemical Trading",
    "Commercial Bank",
    "Exchange Company",
    "General Trading",
    "Precision Machinery",
]
FLOOR = 0.82  # the default review threshold / recall floor


@dataclass(slots=True)
class Case:
    """One screened message: its candidate hits, their features and labels."""

    group: str
    positive: bool
    hits: list[RawHit]
    xs: list[list[float]]
    ys: list[int]


@dataclass
class ShadowReport:
    suppress_below: float
    fp_alerts: int = 0
    fp_alerts_suppressed: int = 0
    positives: int = 0
    positives_lost: int = 0
    lost: list[str] = field(default_factory=list)

    @property
    def fp_reduction(self) -> float:
        return self.fp_alerts_suppressed / self.fp_alerts if self.fp_alerts else 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "suppress_below": self.suppress_below,
            "fp_alerts": self.fp_alerts,
            "fp_alerts_suppressed": self.fp_alerts_suppressed,
            "fp_reduction": round(self.fp_reduction, 4),
            "must_hit_positives": self.positives,
            "must_hit_lost": self.positives_lost,
        }


def synthetic_watchlist(
    seed: int = 5, individuals: int = 80, organisations: int = 40
) -> ListSnapshot:
    rng = random.Random(seed)
    entries: list[WatchlistEntry] = []
    for i in range(individuals):
        entries.append(
            WatchlistEntry(
                list_id="SYNTH_TRAIN",
                entry_id=f"SY-{i:04d}",
                entry_type="individual",
                name=fake_name(rng, rng.choice([2, 3, 3])),
                dates_of_birth=[
                    f"{rng.randint(1945, 1995)}-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}"
                ],
                nationalities=[rng.choice(COUNTRIES)],
            )
        )
    for i in range(organisations):
        entries.append(
            WatchlistEntry(
                list_id="SYNTH_TRAIN",
                entry_id=f"SY-{1000 + i:04d}",
                entry_type="organisation",
                name=" ".join(
                    [fake_name(rng, 1), rng.choice(ORG_WORDS), rng.choice(["LLC", "Ltd", "JSC"])]
                ),
                countries=[rng.choice(COUNTRIES)],
            )
        )
    return ListSnapshot(
        list_id="SYNTH_TRAIN",
        list_type=ListType.SANCTIONS,
        source="synthetic",
        published_at=datetime(2026, 1, 1, tzinfo=UTC),
        content_hash=content_hash(entries),
        entries=entries,
    )


def _case(
    index: WatchlistIndex,
    subjects: list[Subject],
    *,
    group: str,
    target: str | None,
    entity: EntityRequest | None = None,
) -> Case:
    hits, _ = Matcher(index, FLOOR).screen(subjects)
    ctx = scoring_context(subjects, entity)
    xs = [features(h, index.entries[h.entry_idx], ctx) for h in hits]
    ys = [int(target is not None and index.entries[h.entry_idx].entry_id == target) for h in hits]
    return Case(group, target is not None, hits, xs, ys)


def _message(index: WatchlistIndex, msg: str, *, mx: bool, group: str, target: str | None) -> Case:
    cpm: CanonicalPayment = parse_mx(msg.encode()) if mx else parse_mt(msg)
    return _case(index, extract_subjects(cpm), group=group, target=target)


def _entity(index: WatchlistIndex, req: EntityRequest, *, group: str, target: str | None) -> Case:
    return _case(index, entity_subjects(req), group=group, target=target, entity=req)


def _other_dob(rng: random.Random, dob: str) -> str:
    year = int(dob[:4])
    shift = rng.choice([-1, 1]) * rng.randint(4, 25)
    return f"{year + shift}-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}"


def cases(index: WatchlistIndex, *, split: str, seed: int, negatives: int = 150) -> Iterator[Case]:
    """split: "train" (even entries), "eval" (odd entries) or "all"."""
    rng = random.Random(seed)
    chosen = [
        e
        for i, e in enumerate(index.entries)
        if split == "all" or (i % 2 == 0) == (split == "train")
    ]
    for entry in chosen:
        individual = entry.entry_type == "individual"
        home = (entry.nationalities or entry.countries or ["GB"])[0]
        for obf, fn in {"C.1-exact": lambda n: n, **OBFUSCATIONS}.items():
            if not applicable(obf, entry, entry.name):
                continue
            variant = fn(entry.name)
            for fld, msg in _fields(variant).items():
                if fld not in FIELDS:
                    continue
                if fld in {"MT:59", "MX:Cdtr"} and rng.random() < 0.5:
                    country = home if rng.random() < 0.5 else rng.choice(COUNTRIES)
                    party = PartySpec(name=variant, country=country)
                    msg = (
                        mt103(beneficiary=party, seed=rng.randint(0, 10_000))
                        if fld == "MT:59"
                        else msg
                    )
                yield _message(
                    index,
                    msg,
                    mx=fld.startswith("MX"),
                    group=f"{entry.entry_id}|{obf}|{fld}",
                    target=entry.entry_id,
                )
            # Entity screening: matching or missing DOB is a true match ...
            dob = entry.dates_of_birth[0] if entry.dates_of_birth else None
            kind = "individual" if individual else "organisation"
            yield _entity(
                index,
                EntityRequest(
                    variant,
                    country=rng.choice([home, None]),
                    date_of_birth=rng.choice([dob, None]),
                    entity_type=kind,
                ),
                group=f"{entry.entry_id}|{obf}|ENTITY",
                target=entry.entry_id,
            )
            # ... a namesake with a conflicting DOB and country is not.
            other = rng.choice([c for c in COUNTRIES if c != home])
            if dob is not None:
                yield _entity(
                    index,
                    EntityRequest(
                        variant,
                        country=rng.choice([other, None]),
                        date_of_birth=_other_dob(rng, dob),
                        entity_type="individual",
                    ),
                    group=f"namesake|{entry.entry_id}|{obf}",
                    target=None,
                )
            elif not individual:
                yield _entity(
                    index,
                    EntityRequest(variant, country=other, entity_type="individual"),
                    group=f"namesake-type|{entry.entry_id}|{obf}",
                    target=None,
                )
    for i in range(negatives):
        name = fake_company(rng) if i % 3 == 0 else fake_name(rng, rng.choice([2, 3]))
        msg = mt103(beneficiary=PartySpec(name=name), seed=seed * 1000 + i)
        yield _message(index, msg, mx=False, group=f"neg|{name}", target=None)


def fixture_cases(index: WatchlistIndex) -> Iterator[Case]:
    """Recall-benchmark positives on the real fixture lists (must never be suppressed)."""
    for entry in index.entries:
        if entry.list_type.value != "sanctions" or entry.entry_type in {"vessel", "aircraft"}:
            continue
        for name, kind in entry.all_names():
            if kind == "weak_alias":
                continue
            for obf, fn in {"C.1-exact": lambda n: n, **OBFUSCATIONS}.items():
                if not applicable(obf, entry, name):
                    continue
                for fld, msg in _fields(fn(name)).items():
                    if fld in FIELDS:
                        yield _message(
                            index,
                            msg,
                            mx=fld.startswith("MX"),
                            group=f"{entry.entry_id}|{obf}|{fld}",
                            target=entry.entry_id,
                        )


def training_pairs(all_cases: list[Case]) -> tuple[list[list[float]], list[int]]:
    """(features, labels) for training. Incidental hits on *other* entries inside a positive
    message are left out: the syllable-based name generator makes such collisions far more
    common than in real lists, and learning from them teaches the model to distrust partial
    (missing / extra middle name) matches instead of using context (DOB, country, type)."""
    xs: list[list[float]] = []
    ys: list[int] = []
    for c in all_cases:
        for x, y in zip(c.xs, c.ys, strict=True):
            if c.positive and y == 0:
                continue
            xs.append(x)
            ys.append(y)
    return xs, ys


def shadow_evaluate(scorer: Any, all_cases: list[Case], suppress_below: float) -> ShadowReport:
    """Simulated effect of the scorer: an alert is "suppressed" when every hit in it scores
    below ``suppress_below``; a must-hit positive is "lost" when its target hit does."""
    rep = ShadowReport(suppress_below)
    for c in all_cases:
        if not c.hits:
            continue
        scores = [scorer.probability(x) for x in c.xs]
        if c.positive:
            target = [s for s, y in zip(scores, c.ys, strict=True) if y == 1]
            if not target:
                continue  # deterministic miss (the recall benchmark's job, not the scorer's)
            rep.positives += 1
            if max(target) < suppress_below:
                rep.positives_lost += 1
                rep.lost.append(c.group)
        else:
            rep.fp_alerts += 1
            if all(s < suppress_below for s in scores):
                rep.fp_alerts_suppressed += 1
    return rep
