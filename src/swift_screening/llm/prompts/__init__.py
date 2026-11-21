"""Versioned prompts. A prompt file ``<name>.<version>.txt`` is immutable once released:
change behaviour by adding a new version, so the ``prompt_version`` recorded with a result
always refers to the exact text that produced it."""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache
from pathlib import Path

PROMPT_DIR = Path(__file__).parent
CURRENT = {"extract_entities": "v1", "explain_hits": "v1"}
USER_MARKER = "\n===USER===\n"


@dataclass(frozen=True, slots=True)
class Prompt:
    name: str
    version: str
    system: str
    template: str

    @property
    def prompt_version(self) -> str:
        return f"{self.name}.{self.version}"

    def render(self, **values: str) -> str:
        # str.replace, not str.format: payment text may contain braces.
        out = self.template
        for k, v in values.items():
            out = out.replace("{" + k + "}", v)
        return out


@cache
def load_prompt(name: str, version: str | None = None) -> Prompt:
    version = version or CURRENT[name]
    text = (PROMPT_DIR / f"{name}.{version}.txt").read_text(encoding="utf-8")
    system, _, template = text.replace("\r\n", "\n").partition(USER_MARKER)
    return Prompt(name, version, system.strip(), template.strip())
