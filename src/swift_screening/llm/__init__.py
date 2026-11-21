"""LLM layer (Phase 2): pluggable providers, resilience wrapper and versioned prompts.

Nothing in the screening path *requires* an LLM. The default provider is ``NullLLMProvider``;
every caller falls back to deterministic behaviour when a provider is missing, slow or wrong.
"""

from swift_screening.llm.base import (
    CircuitBreaker,
    LLMCallRecord,
    LLMError,
    LLMUnavailable,
    ResilientLLM,
)
from swift_screening.llm.prompts import Prompt, load_prompt

__all__ = [
    "CircuitBreaker",
    "LLMCallRecord",
    "LLMError",
    "LLMUnavailable",
    "Prompt",
    "ResilientLLM",
    "load_prompt",
]
