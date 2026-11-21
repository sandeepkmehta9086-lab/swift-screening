"""Classify a configuration change as lowering, raising or neutral for screening sensitivity.

Used by config reload, rule-mining proposals and the CI change gate. The rule of Agent.md
section 8 applies: when a change's effect on sensitivity is not known, it is treated as
*lowering* (it then needs a compliance approval record).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from swift_screening.config.models import TenantConfig

Direction = Literal["lowering", "raising", "neutral"]
SEVERITY = {"PASS": 0, "REVIEW": 1, "BLOCK": 2}

# Settings that cannot weaken a decision (ops, privacy, shadow-only, case handling).
NEUTRAL_PREFIXES = (
    "name",
    "api_key_sha256",
    "rate_limit_per_minute",
    "max_body_bytes",
    "cases.",
    "batch.",
    "scorer.",  # shadow only: never decides
    "dlq.",
    "drift.",
    "llm.explain",
    "llm.timeout_ms",
    "llm.max_free_text_chars",
    "llm.allow_external",
    "stateless",
    "public_mode",
    "governance.min_support",
)
# Higher value = less sensitive.
HIGHER_IS_LOWER = (
    "thresholds.review",
    "thresholds.block",
    "thresholds.block_min_name_tokens",
    "lists.default_sla_hours",
    "lists.sla_hours.",
    "semantic.min_similarity",
    "screening_timeout_ms",
)
ACTION_FIELDS = ("identifier_hit_action", "pep_action", "internal_list_action")
HOLD_FLAG_FIELDS = (
    "lists.stale_action",
    "llm.unavailable_action",
    "translation.truncation_action",
)
SET_FIELDS = ("lists.enabled", "lists.required")  # removing members lowers sensitivity
ON_OFF_FIELDS = ("llm.extract", "semantic.enabled", "semantic.acronyms")  # off = lowering


@dataclass(frozen=True, slots=True)
class Change:
    path: str
    old: Any
    new: Any
    direction: Direction
    why: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "old": self.old,
            "new": self.new,
            "direction": self.direction,
            "why": self.why,
        }


def _flatten(data: Any, prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(data, dict):
        for k, v in data.items():
            key = f"{prefix}{k}"
            if isinstance(v, dict) and k not in {"sla_hours"}:
                out.update(_flatten(v, key + "."))
            elif k == "sla_hours" and isinstance(v, dict):
                for lid, hrs in v.items():
                    out[f"{key}.{lid}"] = hrs
            else:
                out[key] = v
    return out


def _embargo(items: list[dict[str, Any]], key: str) -> dict[str, dict[str, Any]]:
    return {str(i[key]): i for i in items or []}


def _classify_embargo(path: str, old: Any, new: Any, key: str) -> list[Change]:
    out: list[Change] = []
    o, n = _embargo(old or [], key), _embargo(new or [], key)
    for k in o.keys() - n.keys():
        out.append(Change(f"{path}[{k}]", o[k], None, "lowering", "embargo rule removed"))
    for k in n.keys() - o.keys():
        out.append(Change(f"{path}[{k}]", None, n[k], "raising", "embargo rule added"))
    for k in o.keys() & n.keys():
        a, b = o[k], n[k]
        if SEVERITY.get(b.get("action", ""), 0) < SEVERITY.get(a.get("action", ""), 0):
            out.append(
                Change(f"{path}[{k}].action", a["action"], b["action"], "lowering", "weaker action")
            )
        elif SEVERITY.get(b.get("action", ""), 0) > SEVERITY.get(a.get("action", ""), 0):
            out.append(
                Change(
                    f"{path}[{k}].action", a["action"], b["action"], "raising", "stronger action"
                )
            )
        lost = set(a.get("names", [])) - set(b.get("names", []))
        gained = set(b.get("names", [])) - set(a.get("names", []))
        if lost:
            out.append(
                Change(f"{path}[{k}].names", sorted(lost), None, "lowering", "names removed")
            )
        if gained:
            out.append(Change(f"{path}[{k}].names", None, sorted(gained), "raising", "names added"))
        if a.get("country") != b.get("country"):
            out.append(
                Change(
                    f"{path}[{k}].country",
                    a.get("country"),
                    b.get("country"),
                    "lowering",
                    "unknown effect",
                )
            )
    return out


def classify(old: TenantConfig | None, new: TenantConfig) -> list[Change]:
    """Every behavioural difference between two tenant configs, with its direction."""
    if old is None:
        return []
    od = old.model_dump(mode="json")
    nd = new.model_dump(mode="json")
    changes: list[Change] = []
    for field, key in (("embargo_countries", "code"), ("embargo_regions", "id")):
        changes += _classify_embargo(field, od.pop(field, []), nd.pop(field, []), key)
    fo, fn = _flatten(od), _flatten(nd)
    for path in sorted(fo.keys() | fn.keys()):
        a, b = fo.get(path), fn.get(path)
        if a == b:
            continue
        changes.append(_one(path, a, b))
    return changes


def _one(path: str, a: Any, b: Any) -> Change:
    if path.startswith(NEUTRAL_PREFIXES):
        return Change(path, a, b, "neutral", "no effect on decisions")
    if (
        path.startswith(HIGHER_IS_LOWER)
        and isinstance(a, int | float)
        and isinstance(b, int | float)
    ):
        return Change(path, a, b, "lowering" if b > a else "raising", "threshold moved")
    if path in ACTION_FIELDS or path.endswith(".action"):
        sa, sb = SEVERITY.get(str(a), 0), SEVERITY.get(str(b), 0)
        return Change(path, a, b, "lowering" if sb < sa else "raising", "action changed")
    if path in HOLD_FLAG_FIELDS:
        return Change(path, a, b, "lowering" if b == "flag" else "raising", "hold/flag changed")
    if path in SET_FIELDS:
        removed = set(a or []) - set(b or [])
        return Change(
            path,
            a,
            b,
            "lowering" if removed else "raising",
            "lists removed" if removed else "lists added",
        )
    if path in ON_OFF_FIELDS:
        return Change(path, a, b, "lowering" if not b else "raising", "feature switched")
    # governance.compliance_approvers, policy.engine, anything new or unknown: conservative.
    return Change(
        path, a, b, "lowering", "effect unknown: treated as lowering (Agent.md section 8)"
    )


def overall(changes: list[Change]) -> Direction:
    if any(c.direction == "lowering" for c in changes):
        return "lowering"
    if any(c.direction == "raising" for c in changes):
        return "raising"
    return "neutral"
