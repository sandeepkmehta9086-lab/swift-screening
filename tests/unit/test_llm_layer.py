"""Phase 2 LLM layer: providers, resilience (timeout / retry / circuit breaker), prompts."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from swift_screening.adapters import NullLLMProvider
from swift_screening.interfaces import LLMProvider
from swift_screening.llm.base import CircuitBreaker, LLMError, LLMUnavailable, ResilientLLM
from swift_screening.llm.prompts import load_prompt
from swift_screening.llm.providers import (
    AnthropicProvider,
    LocalHeuristicProvider,
    OpenAICompatibleProvider,
    ScriptedLLMProvider,
    build_provider,
)


# --------------------------------------------------------------------------- interface
@pytest.mark.parametrize(
    "provider",
    [
        NullLLMProvider(),
        LocalHeuristicProvider(),
        ScriptedLLMProvider(["x"]),
        AnthropicProvider(client=object()),
        OpenAICompatibleProvider("http://127.0.0.1:11434/v1", "m"),
    ],
)
def test_providers_conform_to_interface(provider: Any) -> None:
    assert isinstance(provider, LLMProvider)


def test_build_provider() -> None:
    assert build_provider("null").name == "null"
    assert build_provider("local-heuristic").name == "local-heuristic"
    assert build_provider("anthropic").external is True
    assert build_provider("anthropic").model == "claude-opus-5-5"
    assert (
        build_provider("ollama", base_url="http://localhost:11434/v1", model="m").external is False
    )
    assert build_provider("openai", base_url="https://api.example.com/v1", model="m").external
    assert (
        build_provider(
            "openai", base_url="https://api.example.com/v1", model="m", external=False
        ).external
        is False
    )
    with pytest.raises(ValueError):
        build_provider("openai")
    with pytest.raises(ValueError):
        build_provider("nope")


@pytest.mark.parametrize(
    "url,external",
    [
        ("http://localhost:8000/v1", False),
        ("http://127.0.0.1:8000/v1", False),
        ("http://10.1.2.3/v1", False),
        ("http://192.168.0.5/v1", False),
        ("http://vllm.internal/v1", False),
        ("https://api.openai.example/v1", True),
        ("http://8.8.8.8/v1", True),
    ],
)
def test_external_detection(url: str, external: bool) -> None:
    assert OpenAICompatibleProvider(url, "m").external is external


# --------------------------------------------------------------------------- resilience
def test_null_provider_is_unavailable_without_retry() -> None:
    llm = ResilientLLM(NullLLMProvider())
    assert not llm.configured
    with pytest.raises(LLMUnavailable):
        llm.complete("x")
    assert llm.breaker.state == "closed"  # "no provider" is not a provider failure


def test_retry_then_success() -> None:
    p = ScriptedLLMProvider([LLMError("boom"), "ok"])
    llm = ResilientLLM(p, retries=1, backoff_s=0)
    text, rec = llm.complete("x", purpose="t", prompt_version="v")
    assert text == "ok" and rec.attempts == 2 and rec.ok and rec.prompt_version == "v"


def test_retries_exhausted_raise_unavailable() -> None:
    p = ScriptedLLMProvider([LLMError("boom")])
    llm = ResilientLLM(p, retries=2, backoff_s=0)
    with pytest.raises(LLMUnavailable):
        llm.complete("x")
    assert len(p.calls) == 3


def test_provider_unavailable_is_not_retried() -> None:
    p = ScriptedLLMProvider([LLMUnavailable("rejected")])
    llm = ResilientLLM(p, retries=3, backoff_s=0)
    with pytest.raises(LLMUnavailable):
        llm.complete("x")
    assert len(p.calls) == 1


def test_timeout_budget_passed_to_provider() -> None:
    p = ScriptedLLMProvider(["ok"])
    ResilientLLM(p).complete("x", timeout_s=1.5)
    assert 0 < p.calls[0]["timeout_s"] <= 1.5


def test_zero_budget_never_calls_provider() -> None:
    p = ScriptedLLMProvider(["ok"])
    with pytest.raises(LLMUnavailable):
        ResilientLLM(p).complete("x", timeout_s=0.0)
    assert p.calls == []


def test_circuit_breaker_opens_and_half_opens() -> None:
    br = CircuitBreaker(threshold=2, cooldown_s=0.05)
    p = ScriptedLLMProvider([LLMError("down")])
    llm = ResilientLLM(p, retries=0, backoff_s=0, breaker=br)
    for _ in range(2):
        with pytest.raises(LLMUnavailable):
            llm.complete("x")
    assert br.state == "open"
    calls = len(p.calls)
    with pytest.raises(LLMUnavailable, match="circuit open"):
        llm.complete("x")
    assert len(p.calls) == calls  # open circuit: no outbound call at all
    import time

    time.sleep(0.06)
    assert br.state == "half_open" and br.allow()
    br.success()
    assert br.state == "closed"


# --------------------------------------------------------------------------- providers
def _openai(handler: Any, **kw: Any) -> OpenAICompatibleProvider:
    return OpenAICompatibleProvider(
        "http://127.0.0.1:9/v1", "model-x", transport=httpx.MockTransport(handler), **kw
    )


def test_openai_compatible_request_and_response() -> None:
    seen: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"] = str(req.url)
        seen["auth"] = req.headers.get("authorization")
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "hello"}}]})

    out = _openai(handler, api_key="k").complete("prompt", system="sys", max_tokens=55)
    assert out == "hello"
    assert seen["url"].endswith("/v1/chat/completions") and seen["auth"] == "Bearer k"
    assert seen["body"]["model"] == "model-x" and seen["body"]["max_tokens"] == 55
    assert seen["body"]["messages"][0] == {"role": "system", "content": "sys"}


@pytest.mark.parametrize("status,exc", [(500, LLMError), (429, LLMError), (400, LLMUnavailable)])
def test_openai_compatible_errors(status: int, exc: type[Exception]) -> None:
    with pytest.raises(exc):
        _openai(lambda r: httpx.Response(status, json={})).complete("p")


def test_openai_compatible_bad_shape_and_network() -> None:
    with pytest.raises(LLMError):
        _openai(lambda r: httpx.Response(200, json={"nope": 1})).complete("p")

    def boom(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=req)

    with pytest.raises(LLMError):
        _openai(boom).complete("p")


class FakeAnthropic:
    """Stands in for ``anthropic.Anthropic`` (records the request, returns a message)."""

    def __init__(self, response: Any = None, error: Exception | None = None) -> None:
        self.kwargs: dict[str, Any] = {}
        self.timeout: float | None = None
        self.response = response
        self.error = error
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def with_options(self, timeout: float) -> FakeAnthropic:
        self.timeout = timeout
        return self

    def _create(self, **kwargs: Any) -> Any:
        self.kwargs = kwargs
        if self.error:
            raise self.error
        return self.response


def _msg(text: str, stop: str = "end_turn") -> Any:
    return SimpleNamespace(
        stop_reason=stop,
        content=[
            SimpleNamespace(type="thinking", thinking=""),
            SimpleNamespace(type="text", text=text),
        ],
    )


def test_anthropic_provider_request_shape() -> None:
    fake = FakeAnthropic(_msg('{"entities": []}'))
    out = AnthropicProvider(client=fake).complete("p", system="s", max_tokens=300, timeout_s=2.0)
    assert out == '{"entities": []}'
    assert fake.timeout == 2.0
    k = fake.kwargs
    assert k["model"] == "claude-opus-5-5" and k["system"] == "s" and k["max_tokens"] == 300
    assert k["messages"] == [{"role": "user", "content": "p"}]
    assert k["fallbacks"] == "default" and "server-side-fallback-2026-07-01" in k["betas"]


def test_anthropic_refusal_is_unavailable() -> None:
    with pytest.raises(LLMUnavailable):
        AnthropicProvider(client=FakeAnthropic(_msg("", stop="refusal"))).complete("p")


class _StatusError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__("err")
        self.status_code = status


@pytest.mark.parametrize("status,exc", [(500, LLMError), (429, LLMError), (401, LLMUnavailable)])
def test_anthropic_error_mapping(status: int, exc: type[Exception]) -> None:
    with pytest.raises(exc):
        AnthropicProvider(client=FakeAnthropic(error=_StatusError(status))).complete("p")


def test_anthropic_without_sdk_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins

    real = builtins.__import__

    def no_sdk(name: str, *a: Any, **k: Any) -> Any:
        if name == "anthropic":
            raise ImportError("no sdk")
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", no_sdk)
    with pytest.raises(LLMUnavailable, match="not installed"):
        AnthropicProvider().complete("p")


def test_local_heuristic_extraction_offsets_are_exact() -> None:
    text = "INV 77 PAYMENT TO Zarkhov Industrial Holdings FOR GOODS"
    prompt = load_prompt("extract_entities").render(field="MT:70", text=text)
    ents = json.loads(LocalHeuristicProvider().complete(prompt))["entities"]
    assert ents and all(text[e["start"] : e["end"]] == e["text"] for e in ents)
    assert any("Zarkhov Industrial Holdings" in e["text"] for e in ents)


# --------------------------------------------------------------------------- prompts
def test_prompts_are_versioned_and_split() -> None:
    p = load_prompt("extract_entities")
    assert p.prompt_version == "extract_entities.v1"
    assert "untrusted DATA" in p.system and "{text}" in p.template
    e = load_prompt("explain_hits")
    assert e.prompt_version == "explain_hits.v1" and "{evidence}" in e.template


def test_prompt_render_is_not_format_string() -> None:
    p = load_prompt("extract_entities")
    out = p.render(field="MT:70", text="a {b} {field} c")  # braces in payment text are data
    assert "a {b} {field} c" in out
