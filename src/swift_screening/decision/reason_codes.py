"""Registry of reason codes. Every non-PASS decision carries at least one of these."""

from __future__ import annotations

from enum import StrEnum


class ReasonCode(StrEnum):
    NO_MATCH = "NO_MATCH"
    HIT_SANCTIONS = "HIT_SANCTIONS"
    HIT_PEP = "HIT_PEP"
    HIT_INTERNAL = "HIT_INTERNAL"
    HIT_IDENTIFIER = "HIT_IDENTIFIER"
    EMBARGO_COUNTRY = "EMBARGO_COUNTRY"
    EMBARGO_REGION = "EMBARGO_REGION"
    PARSE_FAILED = "PARSE_FAILED"
    PARSE_WARNING = "PARSE_WARNING"
    LIST_STALE = "LIST_STALE"
    LIST_UNAVAILABLE = "LIST_UNAVAILABLE"
    TRUNCATION_SUSPECTED = "TRUNCATION_SUSPECTED"
    TIMEOUT = "TIMEOUT"
    INTERNAL_ERROR = "INTERNAL_ERROR"
    POSSIBLE_DUPLICATE = "POSSIBLE_DUPLICATE"
    # Phase 2 (AI layer)
    LLM_UNAVAILABLE_FREE_TEXT = "LLM_UNAVAILABLE_FREE_TEXT"
    PROMPT_INJECTION_SUSPECTED = "PROMPT_INJECTION_SUSPECTED"
    SCORER_UNAVAILABLE = "SCORER_UNAVAILABLE"
    TRUNCATION_DETECTED = "TRUNCATION_DETECTED"
    # Phase 3 (self-healing)
    INDEX_UNAVAILABLE = "INDEX_UNAVAILABLE"
    SEMANTIC_UNAVAILABLE = "SEMANTIC_UNAVAILABLE"
    POLICY_ENGINE_UNAVAILABLE = "POLICY_ENGINE_UNAVAILABLE"


DESCRIPTIONS: dict[ReasonCode, str] = {
    ReasonCode.NO_MATCH: "No candidate reached the review threshold on the listed list versions.",
    ReasonCode.HIT_SANCTIONS: "A party or text matched a sanctions list entry.",
    ReasonCode.HIT_PEP: "A party matched a politically exposed person entry.",
    ReasonCode.HIT_INTERNAL: "A party matched a tenant internal/private list entry.",
    ReasonCode.HIT_IDENTIFIER: (
        "An identifier (BIC, LEI, IMO, passport, ID) matched a list entry exactly."
    ),
    ReasonCode.EMBARGO_COUNTRY: "A comprehensively embargoed jurisdiction is involved.",
    ReasonCode.EMBARGO_REGION: "A sanctioned region or city is referenced.",
    ReasonCode.PARSE_FAILED: (
        "The message could not be parsed reliably; held for review (fail closed)."
    ),
    ReasonCode.PARSE_WARNING: "The message parsed with warnings.",
    ReasonCode.LIST_STALE: "At least one watchlist is older than its freshness SLA.",
    ReasonCode.LIST_UNAVAILABLE: "No usable snapshot of a required watchlist is loaded.",
    ReasonCode.TRUNCATION_SUSPECTED: "A name looks truncated by field length limits.",
    ReasonCode.TIMEOUT: "Screening exceeded its latency budget; held for review (fail closed).",
    ReasonCode.INTERNAL_ERROR: "An internal error occurred; held for review (fail closed).",
    ReasonCode.POSSIBLE_DUPLICATE: "The message is flagged as a possible duplicate emission.",
    ReasonCode.LLM_UNAVAILABLE_FREE_TEXT: (
        "LLM free-text extraction was enabled but unavailable; free text was screened by the "
        "rules extractor only."
    ),
    ReasonCode.PROMPT_INJECTION_SUSPECTED: (
        "Free text contains instructions aimed at an AI system; treated as data, no effect on "
        "the decision."
    ),
    ReasonCode.SCORER_UNAVAILABLE: (
        "The precision scorer failed; the deterministic decision stands unchanged."
    ),
    ReasonCode.TRUNCATION_DETECTED: (
        "A field of the MT message is a truncated form of its MX counterpart; the untruncated "
        "value was screened."
    ),
    ReasonCode.INDEX_UNAVAILABLE: (
        "The watchlist candidate index could not be used; names were not matched, so the "
        "message is held for review (fail closed)."
    ),
    ReasonCode.SEMANTIC_UNAVAILABLE: (
        "The semantic matcher failed; candidates came from the deterministic (fuzzy, phonetic, "
        "identifier) layer only."
    ),
    ReasonCode.POLICY_ENGINE_UNAVAILABLE: (
        "The configured policy engine (OPA) could not be reached; the built-in rules decided "
        "and the message is held for review at least (fail closed)."
    ),
}
