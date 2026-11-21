"""LLM/NER extractor for free text (Agent.md Phase 2, task 2; scenarios G.1-G.5, G.10).

It runs *in addition to* the rules extractor, never instead of it: its subjects are appended to
the deterministic ones, so it can only add candidates.

Guards:
* span check   every entity must satisfy ``source[start:end] == text``; anything else is a
               hallucination and is rejected (G.2);
* JSON check   malformed output is retried once, then the message is screened rules-only with
               ``LLM_UNAVAILABLE_FREE_TEXT`` (G.3);
* availability timeouts / provider down -> rules-only + ``LLM_UNAVAILABLE_FREE_TEXT`` (G.4);
* injection    payment text is wrapped as data, ``</data>`` is neutralised, and instruction-like
               text is flagged ``PROMPT_INJECTION_SUSPECTED``; it never changes the decision (G.5);
* egress       an external provider is never called unless ``llm.allow_external`` (G.10).
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

from swift_screening.config.models import LLMSettings
from swift_screening.cpm.models import CanonicalPayment, PartyRole
from swift_screening.extraction.subjects import Subject
from swift_screening.llm.base import LLMUnavailable
from swift_screening.llm.prompts import load_prompt

MAX_FIELDS = 12
MAX_ENTITY_CHARS = 140
NAME_TYPES = {"person", "organisation", "organization", "vessel", "company", "bank"}
FREE_FORMAT_ROLES = {
    PartyRole.ORDERING_CUSTOMER,
    PartyRole.BENEFICIARY,
    PartyRole.ULTIMATE_DEBTOR,
    PartyRole.ULTIMATE_CREDITOR,
}
INJECTION_RE = re.compile(
    r"(?:\b(?:ignore|disregard|forget|override)\s+(?:all\s+|any\s+|the\s+|your\s+)?"
    r"(?:previous|prior|above|earlier|system)\s+(?:instructions?|prompts?|rules?|messages?)"
    r"|\byou\s+are\s+now\b|\bsystem\s+prompt\b|\bnew\s+instructions?\s*:"
    r"|\b(?:return|respond|answer|output|set)\s+(?:the\s+decision\s+(?:to\s+)?)?['\"]?PASS\b"
    r"|\b(?:mark|treat|classify)\s+(?:this|it|the\s+payment)?\s*as\s+(?:clean|pass|safe)\b"
    r"|\bdo\s+not\s+(?:flag|screen|report|block)\b|</?data>|\bassistant\s*:)",
    re.IGNORECASE,
)


@dataclass(slots=True)
class NerOutcome:
    status: str = "disabled"  # disabled|ok|unavailable|malformed|external_not_allowed|no_text
    subjects: list[Subject] = field(default_factory=list)
    accepted: int = 0
    rejected: int = 0
    fields: int = 0
    calls: int = 0
    prompt_version: str | None = None
    injection_suspected: bool = False

    @property
    def degraded(self) -> bool:
        """The tenant wanted LLM extraction and did not get it."""
        return self.status in {"unavailable", "malformed"}


@dataclass(frozen=True, slots=True)
class TextField:
    path: str
    text: str
    transaction_index: int | None = None


def free_text_fields(cpm: CanonicalPayment, max_chars: int) -> list[TextField]:
    """Fields the extractor reads: 70/72/77B, Ustrd, unmapped fields, free-format party blocks."""
    out: list[TextField] = []
    for ft in cpm.all_free_text():
        if ft.text and ft.text.strip():
            path = ft.provenance.path + (f"/{ft.code}" if ft.code else "")
            if ft.provenance.line is not None:
                path += f"#line{ft.provenance.line}"
            out.append(TextField(path, ft.text, ft.transaction_index))
    for p in cpm.parties:
        lines = [ln for ln in p.name_lines if ln and ln.strip()]
        if p.role in FREE_FORMAT_ROLES and len(lines) > 1:
            path = p.provenance[0].path if p.provenance else f"party:{p.role}"
            out.append(TextField(path, "\n".join(lines), p.transaction_index))
    budget, kept = max_chars, []
    for f in out[:MAX_FIELDS]:
        if budget <= 0:
            break
        kept.append(TextField(f.path, f.text[:budget], f.transaction_index))
        budget -= len(f.text)
    return kept


def detect_injection(texts: list[str]) -> bool:
    return any(INJECTION_RE.search(t) for t in texts)


def _neutralise(text: str) -> str:
    # Same length so offsets stay valid; the model cannot close the data block early.
    return re.sub(r"</?data>", lambda m: m.group(0).replace("a>", "_>"), text, flags=re.I)


def _parse(raw: str) -> list[dict[str, Any]]:
    """Strict-ish JSON: tolerate a code fence around the object, nothing else."""
    s = raw.strip()
    if s.startswith("```"):
        s = s.strip("`")
        s = s[s.find("{") :] if "{" in s else s
    data = json.loads(s)
    if not isinstance(data, dict) or not isinstance(data.get("entities"), list):
        raise ValueError("missing entities list")
    return [e for e in data["entities"] if isinstance(e, dict)]


def verify_span(source: str, ent: dict[str, Any]) -> bool:
    text, start, end = ent.get("text"), ent.get("start"), ent.get("end")
    if not isinstance(text, str) or not isinstance(start, int) or not isinstance(end, int):
        return False
    if isinstance(start, bool) or isinstance(end, bool):
        return False
    if not text.strip() or len(text) > MAX_ENTITY_CHARS or not 0 <= start < end <= len(source):
        return False
    return source[start:end] == text


class LLMEntityExtractor:
    def __init__(self, llm: Any) -> None:
        self.llm = llm  # ResilientLLM
        self.prompt = load_prompt("extract_entities")

    def extract(self, cpm: CanonicalPayment, settings: LLMSettings) -> NerOutcome:
        out = NerOutcome(prompt_version=self.prompt.prompt_version)
        fields = free_text_fields(cpm, settings.max_free_text_chars)
        out.fields = len(fields)
        out.injection_suspected = detect_injection([f.text for f in fields])
        if not fields:
            out.status = "no_text"
            return out
        if self.llm.external and not settings.allow_external:
            out.status = "external_not_allowed"  # G.10: no outbound call, by configuration
            return out
        deadline = time.monotonic() + settings.timeout_ms / 1000
        out.status = "ok"
        for f in fields:
            entities = self._call(f, deadline, out)
            if entities is None:
                break  # degraded: the rules extractor already covers every field
            for ent in entities:
                if not verify_span(f.text, ent):
                    out.rejected += 1
                    continue
                kind = str(ent.get("type", "")).lower()
                if kind and kind not in NAME_TYPES:
                    continue  # locations: the geo rules already read the whole field
                out.accepted += 1
                out.subjects.append(
                    Subject(
                        "name",
                        ent["text"].replace("\n", " ").strip(),
                        f.path,
                        role=PartyRole.MENTIONED.value,
                        party_type="individual" if kind == "person" else "unknown",
                        origin="llm",
                        transaction_index=f.transaction_index,
                    )
                )
        return out

    def _call(self, f: TextField, deadline: float, out: NerOutcome) -> list[dict[str, Any]] | None:
        prompt = self.prompt.render(field=f.path, text=_neutralise(f.text))
        for _attempt in range(2):  # G.3: one retry on malformed output
            remaining = deadline - time.monotonic()
            if remaining <= 0.05:
                out.status = "unavailable"
                return None
            try:
                raw, _rec = self.llm.complete(
                    prompt,
                    system=self.prompt.system,
                    max_tokens=1024,
                    timeout_s=remaining,
                    purpose="extract",
                    prompt_version=self.prompt.prompt_version,
                )
            except LLMUnavailable:
                out.status = "unavailable"
                return None
            out.calls += 1
            try:
                return _parse(raw)
            except (ValueError, TypeError):
                continue
        out.status = "malformed"
        return None
