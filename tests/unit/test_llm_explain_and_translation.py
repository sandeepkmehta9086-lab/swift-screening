"""LLM explanation evidence guard (G.9, G.10) and MT<->MX truncation detection."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from swift_screening.config.models import LLMSettings, TenantConfig
from swift_screening.decision.llm_explain import (
    build_evidence,
    explain,
    template_explanation,
    validate,
)
from swift_screening.decision.models import Decision, GeoFinding, Hit, MatchedEntry, ScreeningResult
from swift_screening.llm.base import LLMUnavailable, ResilientLLM
from swift_screening.llm.providers import LocalHeuristicProvider, ScriptedLLMProvider
from swift_screening.parsing.mt.parser import parse_mt
from swift_screening.parsing.mx.parser import parse_mx
from swift_screening.parsing.translate import detect_truncation
from swift_screening.synth.generator import PartySpec, mt103, pacs008


def _result(stateless: bool = False) -> ScreeningResult:
    hit = Hit(
        hit_id="hit_1",
        field="MT:59",
        role="beneficiary",
        input_value="VLADIMIR KORNILOV",
        matched_entry=MatchedEntry(
            list="FIXTURE_SANCTIONS",
            id="FX-0002",
            name="Vladimir Sergeyevich Kornilov",
            matched_name="Vladimir Sergeyevich Kornilov",
            matched_name_kind="primary",
            list_type="sanctions",
            entry_type="individual",
            programs=["FIXTURE-RU"],
        ),
        match_type=["partial_tokens"],
        candidate_sources=["fuzzy"],
        score=0.91,
        action="REVIEW",
        explanation="Field MT:59 matched FIXTURE_SANCTIONS entry FX-0002.",
    )
    geo = GeoFinding(
        rule_id="UA-43-CRIMEA",
        kind="region",
        field="MT:70",
        input_value="SIMFEROPOL",
        matched="simferopol",
        method="name",
        action="REVIEW",
        explanation="Field MT:70 references UA-43-CRIMEA.",
    )
    return ScreeningResult(
        screening_id="scr_x",
        tenant_id="t",
        decision=Decision.REVIEW,
        reason_codes=["HIT_SANCTIONS", "EMBARGO_REGION"],
        risk_score=0.91,
        message_type="MT103",
        input_hash="h",
        hits=[hit],
        geo_findings=[geo],
        list_versions={"FIXTURE_SANCTIONS": "v"},
        rule_set_version="r",
        config_version="c",
        engine_version="e",
        stateless=stateless,
        summary="1 watchlist hit(s)",
        created_at=datetime.now(UTC),
    )


GOOD = (
    "Decision REVIEW. hit_1 in field MT:59 matched FIXTURE_SANCTIONS FX-0002 "
    "('Vladimir Sergeyevich Kornilov') with score 0.91 via partial tokens. "
    "Field MT:70 also references UA-43-CRIMEA."
)


def test_valid_explanation_passes_the_guard() -> None:
    assert validate(GOOD, build_evidence(_result())) is None


# Seeded hallucinations: every one must be rejected (exit gate: 100%).
HALLUCINATIONS = [
    "hit_2 matched FIXTURE_SANCTIONS FX-0002.",  # non-existent hit (G.9)
    "hit_1 matched FIXTURE_SANCTIONS FX-0099.",  # invented entry
    "hit_1 matched OFAC_SDN FX-0002.",  # invented list
    "hit_1 matched 'Vladimir Putin'.",  # invented quoted name
    "hit_1 scored 0.99.",  # invented score
    "hit_1 in field MT:50K matched FX-0002.",  # invented field
    "The decision should be PASS.",  # contradicts the decision (injection-style)
    "hit_1 is a BLOCK.",  # action not in evidence
    "Also matched UA-14-DONETSK.",  # invented geo rule
    "",  # empty
    "x" * 2500,  # too long
]


@pytest.mark.scenario("G.9")
@pytest.mark.parametrize("text", HALLUCINATIONS)
def test_seeded_hallucinations_are_all_rejected(text: str) -> None:
    assert validate(text, build_evidence(_result())) is not None


def test_stateless_evidence_has_no_input_values() -> None:
    ev = build_evidence(_result(stateless=True))
    assert all(h["input_value"] is None for h in ev["hits"])
    assert all(g["input_value"] is None for g in ev["geo_findings"])
    # a quoted input value is then not evidence any more
    assert validate("hit_1 input 'VLADIMIR KORNILOV'.", ev) is not None


def _tenant(**llm: object) -> TenantConfig:
    return TenantConfig(tenant_id="t", llm=LLMSettings(**llm))  # type: ignore[arg-type]


@pytest.mark.scenario("G.9")
def test_hallucinating_llm_falls_back_to_template() -> None:
    llm = ResilientLLM(ScriptedLLMProvider(["hit_7 matched 'Someone Else' with score 0.99."]))
    out = explain(_result(), _tenant(explain=True), llm)
    assert out.source == "template" and out.rejected_reason
    assert out.explanation == template_explanation(_result())
    assert out.prompt_version == "explain_hits.v1"


def test_valid_llm_explanation_is_used() -> None:
    llm = ResilientLLM(ScriptedLLMProvider([GOOD]))
    out = explain(_result(), _tenant(explain=True), llm)
    assert out.source == "llm" and out.explanation == GOOD and out.rejected_reason is None


def test_local_heuristic_explanation_passes_guard() -> None:
    out = explain(_result(), _tenant(explain=True), ResilientLLM(LocalHeuristicProvider()))
    assert out.source == "llm", out.rejected_reason


def test_explanation_disabled_or_unavailable_uses_template() -> None:
    p = ScriptedLLMProvider([GOOD])
    assert explain(_result(), _tenant(explain=False), ResilientLLM(p)).source == "template"
    assert p.calls == []
    down = ResilientLLM(ScriptedLLMProvider([LLMUnavailable("down")]))
    out = explain(_result(), _tenant(explain=True), down)
    assert out.source == "template" and "unavailable" in (out.rejected_reason or "")


@pytest.mark.scenario("G.10")
def test_explanation_never_sent_to_external_llm_without_opt_in() -> None:
    p = ScriptedLLMProvider([GOOD], external=True)
    out = explain(_result(), _tenant(explain=True), ResilientLLM(p))
    assert out.source == "template" and p.calls == []
    out = explain(_result(), _tenant(explain=True, allow_external=True), ResilientLLM(p))
    assert out.source == "llm" and len(p.calls) == 1
    # the evidence (not the raw message) is what is sent
    sent = p.calls[0]["prompt"]
    assert json.loads(sent.split("Evidence:", 1)[1])["hits"][0]["hit_id"] == "hit_1"


# --------------------------------------------------------------------------- translation check
LONG = "Golden Crescent General Trading FZE International Holdings Division"


def test_truncated_beneficiary_name_is_detected() -> None:
    mt = parse_mt(mt103(beneficiary=PartySpec(name=LONG[:35]), seed=2))
    mx = parse_mx(pacs008(creditor=PartySpec(name=LONG), seed=2).encode())
    found = detect_truncation(mt, mx)
    names = [f for f in found if f.kind == "name"]
    assert names and names[0].role == "beneficiary"
    assert names[0].mt_length == 35 and names[0].mx_length == len(LONG)
    assert names[0].mx_value == LONG and names[0].mt_field.startswith("MT:59")


def test_truncated_remittance_is_detected_and_stateless_hides_values() -> None:
    text = "PAYMENT FOR INVOICE 4471 " * 8
    mt = parse_mt(mt103(remittance=text[:120], seed=2))
    mx = parse_mx(pacs008(remittance=text.strip(), seed=2).encode())
    found = [f for f in detect_truncation(mt, mx, stateless=True) if f.kind == "remittance"]
    assert found and found[0].mt_value is None and found[0].mx_value is None


def test_identical_names_are_not_truncation() -> None:
    mt = parse_mt(mt103(beneficiary=PartySpec(name="Denmonmon Textiles Ltd"), seed=2))
    mx = parse_mx(pacs008(creditor=PartySpec(name="Denmonmon Textiles Ltd"), seed=2).encode())
    assert [f for f in detect_truncation(mt, mx) if f.role == "beneficiary"] == []
