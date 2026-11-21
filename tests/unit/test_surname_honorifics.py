"""Honorific words used as surnames ("El Sheikh", "Ahmed Shaikh", "Ahmad Haji").

Found on the live UK Sanctions List: "ELSHAFEE EL SHEIKH" lost its surname because "Sheikh" was
dropped as a title, so "E. EL SHEIKH" was missed. The fix adds an extra matching form; the
canonical form (scenario C.8: titles are ignored) is unchanged, so recall can only grow.
"""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from swift_screening.config.models import TenantConfig
from swift_screening.decision.models import Decision
from swift_screening.matching.normalize import (
    _honorific_is_surname,
    normalize_name,
    normalize_name_variants,
    normalize_text_tokens,
)
from swift_screening.service import ScreeningService
from swift_screening.synth.generator import PartySpec, mt103, pacs008


def forms(name: str) -> list[str]:
    return [v.full_text for v in normalize_name_variants(name)]


# ------------------------------------------------------------------ normalisation
@pytest.mark.scenario("C.8")
def test_canonical_form_still_drops_titles() -> None:
    assert normalize_name("Elshafee El Sheikh").full_text == "elshafee el"
    assert normalize_name("Sheikh Haji Mohammed Al Rashid").full_text == "mohammed al rashid"


@pytest.mark.parametrize(
    "name,expected",
    [
        ("Elshafee El Sheikh", ["elshafee el", "elshafee el sheikh"]),
        ("E. AL-SHEIKH", ["e al", "e al sheikh"]),
        ("Zakwan Sheikh", ["zakwan", "zakwan sheikh"]),  # trailing surname
        ("Ahmad Haji", ["ahmad", "ahmad haji"]),
        ("Abdulaziz Al Shaikh Trading", ["abd aziz al trading", "abd aziz al shaikh trading"]),
    ],
)
def test_surname_honorific_adds_a_second_form(name: str, expected: list[str]) -> None:
    assert forms(name) == expected


@pytest.mark.parametrize(
    "name",
    [
        "Sheikh Ahmed",  # leading title
        "Sheikh Haji Ahmed",  # stacked titles
        "Dr Ahmed Hassan",
        "John Smith Jr",  # post-nominals are never surnames
        "Ahmed Hassan III",
        "Mr Ahmed Mr",  # "mr" is not a surname-type honorific
        "Sheikh",  # a lone title has no name word before it
        "Sheikh Haji",
        "The Sheikh",  # a stop-word is not a name word
        "Mr 12 Sheikh",  # nor is a number
        "Vladimir Kornilov",
    ],
)
def test_titles_only_have_one_form(name: str) -> None:
    assert len(normalize_name_variants(name)) == 1
    assert normalize_name_variants(name)[0] is normalize_name(name)


def test_free_text_marks_surname_honorific_as_name_token() -> None:
    kinds = {t.text: t.kind for t in normalize_text_tokens("pay Zakwan Sheikh for invoice")}
    assert kinds["sheikh"] == "core"
    kinds = {t.text: t.kind for t in normalize_text_tokens("pay el sheikh")}
    assert kinds["sheikh"] == "core"
    # a title at the start, after a stop-word or after a number stays a title
    kinds = {t.text: t.kind for t in normalize_text_tokens("Sheikh Ahmed")}
    assert kinds["sheikh"] == "honorific"
    kinds = {t.text: t.kind for t in normalize_text_tokens("INV 12 Sheikh Ahmed")}
    assert kinds["sheikh"] == "honorific"
    kinds = {t.text: t.kind for t in normalize_text_tokens("for the Sheikh")}
    assert kinds["sheikh"] == "honorific"
    kinds = {t.text: t.kind for t in normalize_text_tokens("Smith Jr ref 12")}
    assert kinds["jr"] == "honorific"


def test_helper_edges() -> None:
    assert not _honorific_is_surname(["sheikh"], 0)
    assert not _honorific_is_surname(["sheikh"], 0, whole_name=True)
    assert _honorific_is_surname(["al", "dr"], 1)  # any honorific after a particle
    assert not _honorific_is_surname(["ahmed", "jr"], 1, whole_name=True)
    assert not _honorific_is_surname(["ahmed", "sheikh", "x"], 1, whole_name=True)  # not last
    assert not _honorific_is_surname(["no", "1", "sheikh"][1:], 1)  # "1" is not a name word


@settings(max_examples=300, deadline=None)
@given(st.text(max_size=60))
def test_variants_are_monotonic_and_stable(text: str) -> None:
    """The canonical form always comes first (so nothing the old matcher saw is lost), there
    are at most two forms, and each form is a fixed point of normalisation."""
    variants = normalize_name_variants(text)
    assert variants[0] is normalize_name(text)
    assert 1 <= len(variants) <= 2
    for v in variants:
        assert v.full_text in forms(v.full_text)


# ------------------------------------------------------------------ end to end (fixture FX-0012)
@pytest.mark.scenario("C.7")
@pytest.mark.parametrize(
    "value",
    [
        "Z. EL SHEIKH",
        "ZAKWAN SHEIKH",
        "SHEIKH ZAKWAN FADIL EL",
        "Zakwan Fadil El-Sheikh",
        "ZAKWAN FADIL AL SHAIKH",
    ],
)
def test_particle_surname_variants_hit(
    service: ScreeningService, tenant: TenantConfig, value: str
) -> None:
    r = service.screen_mt(mt103(beneficiary=PartySpec(name=value)), tenant)
    assert "FX-0012" in {h.matched_entry.id for h in r.hits}, value
    assert r.decision.severity >= Decision.REVIEW.severity


@pytest.mark.scenario("C.16")
def test_particle_surname_in_free_text(service: ScreeningService, tenant: TenantConfig) -> None:
    r = service.screen_mx(pacs008(remittance="SERVICES FOR ZAKWAN SHEIKH INV 77"), tenant)
    assert "FX-0012" in {h.matched_entry.id for h in r.hits}


def test_common_sheikh_names_do_not_hit_fixture(
    service: ScreeningService, tenant: TenantConfig
) -> None:
    """The extra form must not make the surname alone a match."""
    for i, name in enumerate(["Ahmed Sheikh", "Sheikh Ahmed", "Imran Shaikh", "Omar Haji"]):
        r = service.screen_mt(mt103(beneficiary=PartySpec(name=name), seed=i), tenant)
        assert "FX-0012" not in {h.matched_entry.id for h in r.hits}, name
