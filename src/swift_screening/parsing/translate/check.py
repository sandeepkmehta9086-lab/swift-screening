"""Detect MT fields truncated relative to their MX counterpart.

MT limits a name line to 35 characters and field 70 to 4 x 35; MX allows 140 characters per
name and per Ustrd occurrence. When a payment is translated (or both forms are available) the
MT side can silently lose the end of a name. The service screens *both* messages, so the
untruncated MX value is always screened; this module only reports where truncation happened.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from swift_screening.cpm.models import CanonicalPayment, Party, PartyRole

_NON_ALNUM = re.compile(r"[^0-9A-Z]+")
MIN_LOST_CHARS = 2  # ignore trailing punctuation / a lost full stop
AGENT_ROLES = {
    PartyRole.SENDER,
    PartyRole.RECEIVER,
    PartyRole.INSTRUCTING_AGENT,
    PartyRole.INSTRUCTED_AGENT,
}


@dataclass(frozen=True, slots=True)
class TruncationFinding:
    kind: str  # name | remittance
    mt_field: str
    mx_field: str
    mt_value: str | None
    mx_value: str | None
    mt_length: int
    mx_length: int
    role: str | None = None


def _norm(text: str) -> str:
    return _NON_ALNUM.sub("", text.upper())


def _party_name(p: Party) -> str:
    if p.name:
        return p.name
    lines = [ln.strip() for ln in p.name_lines if ln and ln.strip()]
    return lines[0] if lines else ""


def _path(p: Party, default: str) -> str:
    return p.provenance[0].path if p.provenance else default


def _truncated(mt: str, mx: str) -> bool:
    a, b = _norm(mt), _norm(mx)
    return bool(a) and len(b) - len(a) >= MIN_LOST_CHARS and b.startswith(a)


def detect_truncation(
    mt: CanonicalPayment, mx: CanonicalPayment, *, stateless: bool = False
) -> list[TruncationFinding]:
    out: list[TruncationFinding] = []
    mx_by_role: dict[PartyRole, list[Party]] = {}
    for p in mx.parties:
        mx_by_role.setdefault(p.role, []).append(p)
    for p in mt.parties:
        if p.role in AGENT_ROLES:
            continue
        mt_name = _party_name(p)
        for q in mx_by_role.get(p.role, []):
            mx_name = _party_name(q)
            if _truncated(mt_name, mx_name):
                out.append(
                    TruncationFinding(
                        kind="name",
                        role=p.role.value,
                        mt_field=_path(p, f"MT:{p.role.value}"),
                        mx_field=_path(q, f"MX:{q.role.value}"),
                        mt_value=None if stateless else mt_name,
                        mx_value=None if stateless else mx_name,
                        mt_length=len(mt_name),
                        mx_length=len(mx_name),
                    )
                )
    mt_rmt = " ".join(ft.text for ft in mt.remittance_info)
    mx_rmt = " ".join(ft.text for ft in mx.remittance_info)
    if mt_rmt and _truncated(mt_rmt, mx_rmt):
        out.append(
            TruncationFinding(
                kind="remittance",
                mt_field=mt.remittance_info[0].provenance.path,
                mx_field=mx.remittance_info[0].provenance.path,
                mt_value=None if stateless else mt_rmt,
                mx_value=None if stateless else mx_rmt,
                mt_length=len(mt_rmt),
                mx_length=len(mx_rmt),
            )
        )
    return out
