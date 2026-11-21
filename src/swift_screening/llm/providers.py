"""LLMProvider implementations.

* ``NullLLMProvider``          default; always unavailable (re-exported from adapters).
* ``AnthropicProvider``        Claude via the official ``anthropic`` SDK (``pip install
                               swift-screening[llm]``). External: payment data leaves the
                               deployment, so tenants must set ``llm.allow_external: true``.
* ``OpenAICompatibleProvider`` any ``/chat/completions`` server (vLLM, Ollama, LiteLLM...).
                               Internal when the base URL is a loopback / private host.
* ``LocalHeuristicProvider``   deterministic, offline stand-in used for demos and the Postman
                               collection. It is not a model; it lets the AI paths run end to end.
* ``ScriptedLLMProvider``      test double: returns scripted answers / raises scripted errors and
                               records every call (used to assert "no outbound call", G.10).
"""

from __future__ import annotations

import ipaddress
import json
import re
import threading
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

import httpx

from swift_screening.llm.base import LLMError, LLMUnavailable

DEFAULT_ANTHROPIC_MODEL = "claude-opus-5-5"


class AnthropicProvider:
    name = "anthropic"
    external = True

    def __init__(
        self, model: str = DEFAULT_ANTHROPIC_MODEL, api_key: str | None = None, client: Any = None
    ) -> None:
        self.model = model
        self._client = client
        self._api_key = api_key

    def _get_client(self) -> Any:
        if self._client is None:
            try:
                import anthropic
            except ImportError as exc:  # optional extra not installed
                raise LLMUnavailable("anthropic SDK not installed (extra: llm)") from exc
            # max_retries=0: ResilientLLM owns retries and the overall time budget.
            kwargs: dict[str, Any] = {"max_retries": 0}
            if self._api_key:
                kwargs["api_key"] = self._api_key
            self._client = anthropic.Anthropic(**kwargs)
        return self._client

    def complete(
        self, prompt: str, *, system: str = "", max_tokens: int = 1024, timeout_s: float = 10.0
    ) -> str:
        client = self._get_client()
        try:
            response = client.with_options(timeout=timeout_s).beta.messages.create(
                model=self.model,
                max_tokens=max_tokens,
                system=system,
                messages=[{"role": "user", "content": prompt}],
                # Extraction and explanation are simple, latency-sensitive tasks.
                output_config={"effort": "low"},
                # Re-run a policy decline on a fallback model inside the same call.
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except LLMUnavailable:
            raise
        except Exception as exc:
            # Map every SDK error to a retryable provider error without leaking content.
            status = getattr(exc, "status_code", None)
            if status is not None and 400 <= int(status) < 500 and int(status) not in {408, 429}:
                raise LLMUnavailable(f"anthropic rejected request ({status})") from exc
            raise LLMError(type(exc).__name__) from exc
        if getattr(response, "stop_reason", None) == "refusal":
            raise LLMUnavailable("model declined the request")
        return "".join(
            getattr(b, "text", "") for b in response.content if getattr(b, "type", "") == "text"
        )


def _is_internal_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if host in {"localhost", "ollama", "vllm"} or host.endswith(".internal"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private


class OpenAICompatibleProvider:
    name = "openai-compatible"

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str | None = None,
        external: bool | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self._api_key = api_key
        self.external = (not _is_internal_host(base_url)) if external is None else external
        self._transport = transport

    def complete(
        self, prompt: str, *, system: str = "", max_tokens: int = 1024, timeout_s: float = 10.0
    ) -> str:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        messages = ([{"role": "system", "content": system}] if system else []) + [
            {"role": "user", "content": prompt}
        ]
        body = {"model": self.model, "messages": messages, "max_tokens": max_tokens}
        try:
            with httpx.Client(timeout=timeout_s, transport=self._transport) as c:
                r = c.post(f"{self.base_url}/chat/completions", json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise LLMError(type(exc).__name__) from exc
        if r.status_code in {408, 429} or r.status_code >= 500:
            raise LLMError(f"status {r.status_code}")
        if r.status_code >= 400:
            raise LLMUnavailable(f"provider rejected request ({r.status_code})")
        try:
            return str(r.json()["choices"][0]["message"]["content"] or "")
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMError("unexpected response shape") from exc


# ----------------------------------------------------------------------------- offline / tests
_CAP_SEQ = re.compile(r"\b[A-Z][A-Za-z'\-]+(?:[ \t]+(?:[A-Z][A-Za-z'\-]+|of|al|el|bin|de))*")
_SKIP = {"INV", "INVOICE", "PAYMENT", "REF", "FOR", "THE", "AND", "PO", "NO", "BNF", "ACC"}


class LocalHeuristicProvider:
    """Deterministic, offline stand-in for an NER model. It answers the two versioned prompts:
    entity extraction (capitalised word runs with exact offsets) and explanation (restates the
    evidence). It never sees the network, so it is internal (``external = False``)."""

    name = "local-heuristic"
    external = False

    def complete(
        self, prompt: str, *, system: str = "", max_tokens: int = 1024, timeout_s: float = 10.0
    ) -> str:
        if "<data>" in prompt:
            text = prompt.split("<data>", 1)[1].rsplit("</data>", 1)[0]
            entities = []
            for m in _CAP_SEQ.finditer(text):
                words = [w for w in m.group(0).split() if w.upper().strip(".") not in _SKIP]
                if len(words) < 2:
                    continue
                entities.append(
                    {"text": m.group(0), "start": m.start(), "end": m.end(), "type": "organisation"}
                )
            return json.dumps({"entities": entities})
        if "Evidence:" in prompt:
            ev = json.loads(prompt.split("Evidence:", 1)[1])
            parts = [f"Decision {ev.get('decision')}."]
            for h in ev.get("hits", []):
                parts.append(
                    f"{h['hit_id']} in field {h['field']} matched {h['list']} {h['entry_id']} "
                    f"('{h['entry_name']}') with score {h['score']}."
                )
            return " ".join(parts[:6])
        return ""


class ScriptedLLMProvider:
    """Test double. ``responses`` items are strings (returned), exceptions (raised) or callables
    ``(prompt, system) -> str``; the last item repeats. Every call is recorded."""

    def __init__(
        self,
        responses: list[str | BaseException | Callable[[str, str], str]] | None = None,
        *,
        name: str = "scripted",
        external: bool = False,
    ) -> None:
        self.name = name
        self.external = external
        self._responses = list(responses or [""])
        self.calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def complete(
        self, prompt: str, *, system: str = "", max_tokens: int = 1024, timeout_s: float = 10.0
    ) -> str:
        with self._lock:
            self.calls.append({"prompt": prompt, "system": system, "timeout_s": timeout_s})
            item = self._responses[min(len(self.calls) - 1, len(self._responses) - 1)]
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item(prompt, system)
        return item


def build_provider(
    kind: str,
    *,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    external: bool | None = None,
) -> Any:
    """Provider from settings (``SWIFT_SCREENING_LLM_PROVIDER``)."""
    kind = (kind or "null").lower()
    if kind == "null":
        from swift_screening.adapters import NullLLMProvider

        return NullLLMProvider()
    if kind == "anthropic":
        return AnthropicProvider(model or DEFAULT_ANTHROPIC_MODEL, api_key)
    if kind in {"openai", "openai-compatible", "vllm", "ollama"}:
        if not base_url or not model:
            raise ValueError("openai-compatible provider needs llm_base_url and llm_model")
        return OpenAICompatibleProvider(base_url, model, api_key, external)
    if kind in {"local", "local-heuristic", "demo"}:
        return LocalHeuristicProvider()
    raise ValueError(f"unknown LLM provider {kind!r}")
