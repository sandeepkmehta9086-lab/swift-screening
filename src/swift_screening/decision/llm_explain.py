"""LLM explanations with an evidence guard (Phase 2, task 5; scenario G.9, prime directive 7).

The LLM only *phrases* evidence. Its output is validated after generation and thrown away -
replaced by the deterministic template - if it references anything not in the evidence JSON:

* hit IDs (``hit_N``) must exist;
* list / entry / rule / reason-code IDs (``FX-0002``, ``OFAC_SDN``, ``UA-43-CRIMEA``) must exist;
* field paths (``MT:59``, ``MX:.../Nm``) must exist;
* every single-quoted string must be a value from the evidence;
* every decimal score must be a score from the evidence;
* decision words (PASS/REVIEW/BLOCK) must be the result's decision or a hit action.

The decision itself never comes from the LLM; this module does not touch it.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from swift_screening.config.models import TenantConfig
from swift_screening.decision.models import ScreeningResult
from swift_screening.llm.base import LLMUnavailable
from swift_screening.llm.prompts import load_prompt

MAX_CHARS = 2000
HIT_ID_RE = re.compile(r"\bhit_\d+\b", re.IGNORECASE)
CODE_ID_RE = re.compile(r"\b[A-Z][A-Z0-9]*(?:[-_][A-Z0-9]+)+\b")
FIELD_RE = re.compile(r"\b(?:MT|MX|ENTITY|RAW):[^\s,;()]+")
QUOTED_RE = re.compile(r"(?<![A-Za-z])'([^']{1,200})'")
SCORE_RE = re.compile(r"(?<![\d.])(?:0\.\d{1,4}|1\.0{1,4})(?!\d)")  # "0.99." ends a sentence
DECISION_RE = re.compile(r"\b(PASS|REVIEW|BLOCK)\b")


@dataclass(slots=True)
class Explanation:
    explanation: str
    source: str  # llm | template
    prompt_version: str | None = None
    llm_provider: str | None = None
    rejected_reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "explanation": self.explanation,
            "source": self.source,
            "prompt_version": self.prompt_version,
            "llm_provider": self.llm_provider,
            "rejected_reason": self.rejected_reason,
        }


def build_evidence(result: ScreeningResult) -> dict[str, Any]:
    """Structured evidence the LLM may use. Input values are left out in stateless mode."""
    return {
        "screening_id": result.screening_id,
        "decision": result.decision.value,
        "reason_codes": result.reason_codes,
        "hits": [
            {
                "hit_id": h.hit_id,
                "field": h.field,
                "role": h.role,
                "input_value": None if result.stateless else h.input_value,
                "list": h.matched_entry.list,
                "entry_id": h.matched_entry.id,
                "entry_name": h.matched_entry.name,
                "matched_name": h.matched_entry.matched_name,
                "programs": h.matched_entry.programs,
                "score": h.score,
                "match_type": h.match_type,
                "action": h.action,
            }
            for h in result.hits
        ],
        "geo_findings": [
            {
                "rule_id": g.rule_id,
                "field": g.field,
                "matched": g.matched,
                "input_value": None if result.stateless else g.input_value,
                "action": g.action,
            }
            for g in result.geo_findings
        ],
    }


def template_explanation(result: ScreeningResult) -> str:
    parts = [f"Decision {result.decision.value}: {result.summary}".strip()]
    parts += [h.explanation for h in result.hits if h.explanation]
    parts += [g.explanation for g in result.geo_findings if g.explanation]
    return " ".join(p for p in parts if p)


def _strings(evidence: dict[str, Any]) -> set[str]:
    out: set[str] = set()

    def walk(v: Any) -> None:
        if isinstance(v, str):
            out.add(v)
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)

    walk(evidence)
    return out


def validate(text: str, evidence: dict[str, Any]) -> str | None:
    """None if the text only references evidence; otherwise the reason it was rejected."""
    if not text or not text.strip():
        return "empty output"
    if len(text) > MAX_CHARS:
        return "output too long"
    strings = _strings(evidence)
    lowered = {s.lower() for s in strings}
    hit_ids = {h["hit_id"].lower() for h in evidence["hits"]}
    for m in HIT_ID_RE.findall(text):
        if m.lower() not in hit_ids:
            return f"unknown hit id {m}"
    allowed_codes = {s.upper() for s in strings}
    for m in CODE_ID_RE.findall(text):
        if m.upper() not in allowed_codes:
            return f"unknown identifier {m}"
    fields = {h["field"] for h in evidence["hits"]} | {g["field"] for g in evidence["geo_findings"]}
    for m in FIELD_RE.findall(text):
        if m.rstrip(".") not in fields:
            return f"unknown field {m.rstrip('.')}"
    for m in QUOTED_RE.findall(text):
        if m.strip().lower() not in lowered:
            return "quoted value not in evidence"
    scores = [h["score"] for h in evidence["hits"] if h["score"] is not None]
    for m in SCORE_RE.findall(text):
        if not any(abs(float(m) - s) <= 0.005 for s in scores):
            return f"score {m} not in evidence"
    decisions = {evidence["decision"]} | {h["action"] for h in evidence["hits"]}
    decisions |= {g["action"] for g in evidence["geo_findings"]}
    for m in DECISION_RE.findall(text):
        if m not in decisions:
            return f"decision word {m} contradicts the evidence"
    return None


def explain(result: ScreeningResult, tenant: TenantConfig, llm: Any) -> Explanation:
    """LLM explanation if enabled, allowed and valid; the template otherwise."""
    fallback = template_explanation(result)
    if not tenant.llm.explain:
        return Explanation(fallback, "template", rejected_reason="llm explanations disabled")
    if not llm.configured:
        return Explanation(fallback, "template", rejected_reason="no LLM provider configured")
    if llm.external and not tenant.llm.allow_external:  # G.10
        return Explanation(fallback, "template", rejected_reason="external LLM not allowed")
    prompt = load_prompt("explain_hits")
    evidence = build_evidence(result)
    try:
        text, _rec = llm.complete(
            prompt.render(evidence=json.dumps(evidence, ensure_ascii=False, indent=1)),
            system=prompt.system,
            max_tokens=1024,
            timeout_s=tenant.llm.timeout_ms / 1000,
            purpose="explain",
            prompt_version=prompt.prompt_version,
        )
    except LLMUnavailable as exc:
        return Explanation(
            fallback,
            "template",
            prompt.prompt_version,
            llm.name,
            rejected_reason=f"llm unavailable: {exc}",
        )
    problem = validate(text, evidence)
    if problem is not None:  # G.9: never show an explanation that invents evidence
        return Explanation(fallback, "template", prompt.prompt_version, llm.name, problem)
    return Explanation(text.strip(), "llm", prompt.prompt_version, llm.name)
