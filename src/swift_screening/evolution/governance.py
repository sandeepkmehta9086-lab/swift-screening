"""Rule-mining agent and the proposal review queue (Agent.md Phase 3, tasks 5-6; M.5-M.7).

**Rule mining** reads analyst dispositions/feedback and writes *proposals* - never changes:

* repeated false positives on the same list entry, all scoring below the block threshold
  -> propose raising ``thresholds.review`` just above them (or ``thresholds.block`` when they
  were auto-blocked). Less sensitive: labelled ``sensitivity_lowering`` (M.5);
* repeated confirmed true matches on an entry that only reached REVIEW -> propose lowering
  ``thresholds.block`` so such matches block (a new, more sensitive hit rule; normal path, M.6).

Each proposal carries a YAML diff, its evidence (counts, screening ids, scores) and the expected
effect: frozen-regression recall and a benchmark on the involved entries, before vs after.

**Review queue**: a proposal is approved or rejected by a named reviewer. A
``sensitivity_lowering`` proposal can only be approved by a tenant compliance approver (not its
author), and ``apply`` refuses it unless that approval is present *in the audit log* (exit gate:
a status flag alone is not enough). Applying produces the patched config text and records a
``config_approved`` audit row for the new ``config_version``; the running service only picks it
up through the normal deployment + config reload path (which checks the same record).

**Parser agent** (M.7) clusters dead-lettered parse failures and writes a ``parser_patch``
proposal with masked samples and a test skeleton. It is labelled ``pr_required``: it can never be
applied at runtime; the fix goes through a pull request and CI.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from swift_screening.config.models import AppConfig, TenantConfig
from swift_screening.evolution.sensitivity import classify, overall
from swift_screening.storage.phase3 import Phase3Store

AGENT_ID = "rule-mining-agent"
PARSER_AGENT_ID = "parser-agent"
LOWERING_LABEL = "sensitivity_lowering"


class GovernanceError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _fingerprint(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:32]


def patch_tenant(tenant: TenantConfig, patch: dict[str, Any]) -> TenantConfig:
    """Apply ``{"thresholds.review": 0.9}``-style dotted patches; re-validates the config."""
    data = tenant.model_dump(mode="json")
    for path, value in patch.items():
        node = data
        keys = path.split(".")
        for k in keys[:-1]:
            node = node[k]
        node[keys[-1]] = value
    return TenantConfig.model_validate(data)


def yaml_diff(tenant: TenantConfig, patch: dict[str, Any]) -> str:
    lines = [f"# tenant: {tenant.tenant_id}"]
    for path, new in patch.items():
        node: Any = tenant.model_dump(mode="json")
        for k in path.split("."):
            node = node[k]
        lines.append(f"- {path}: {json.dumps(node)}")
        lines.append(f"+ {path}: {json.dumps(new)}")
    return "\n".join(lines)


# ---------------------------------------------------------------------- effect estimation
EffectFn = Callable[[TenantConfig, TenantConfig, set[str]], dict[str, Any]]


def benchmark_effect(service: Any, cases_file: Path | None = None) -> EffectFn:
    """Expected effect of a config change: frozen-regression recall + a benchmark restricted to
    the involved list entries, for the current and the patched config."""
    from swift_screening.evolution.gates import (
        DEFAULT_CASES,
        load_regression_cases,
        regression_recall,
    )
    from swift_screening.synth.benchmark import run_benchmark

    cases_ = load_regression_cases(cases_file or DEFAULT_CASES)

    def effect(old: TenantConfig, new: TenantConfig, entries: set[str]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for label, t in (("before", old), ("after", new)):
            reg = regression_recall(service, t, cases_)
            bench = run_benchmark(service, t, negatives=60, entry_filter=entries or None)
            out[label] = {
                "regression_recall": round(reg["recall"], 4),
                "regression_missed": reg["missed"],
                "benchmark_recall": round(bench.recall, 4),
                "benchmark_fp_rate": round(bench.fp_rate, 4),
                "benchmark_cases": bench.total,
            }
        out["regression_recall_drop"] = round(
            out["before"]["regression_recall"] - out["after"]["regression_recall"], 4
        )
        return out

    return effect


# ---------------------------------------------------------------------- rule mining
def mine(feedback: list[dict[str, Any]], tenant: TenantConfig) -> list[dict[str, Any]]:
    """Patterns in dispositions -> proposal drafts (no side effects)."""
    min_support = tenant.governance.min_support
    fp: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    tm: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in feedback:
        pair = row.get("pair") or {}
        score = pair.get("score")
        if score is None:
            continue
        key = (str(pair.get("list")), str(pair.get("entry_id")))
        item = {"screening_id": row["screening_id"], "score": float(score), "hit_id": row["hit_id"]}
        (fp if row["label"] == "false_positive" else tm)[key].append(item)
    drafts: list[dict[str, Any]] = []
    th = tenant.thresholds
    for (lst, entry), items in sorted(fp.items()):
        if len(items) < min_support:
            continue
        top = max(i["score"] for i in items)
        if top >= th.block:
            path, new = "thresholds.block", round(min(1.01, top + 0.005), 4)
            what = "auto-BLOCK"
        else:
            path, new = "thresholds.review", round(min(th.block, top + 0.005), 4)
            what = "REVIEW"
        if new <= getattr(th, path.split(".")[1]):
            continue
        drafts.append(
            {
                "title": f"Raise {path} to {new}: {len(items)} false positives on {lst}:{entry}",
                "patch": {path: new},
                "entries": {entry},
                "evidence": {
                    "pattern": "repeated_false_positive",
                    "list": lst,
                    "entry_id": entry,
                    "dispositions": len(items),
                    "max_score": top,
                    "level": what,
                    "screening_ids": sorted({i["screening_id"] for i in items})[:20],
                },
            }
        )
    for (lst, entry), items in sorted(tm.items()):
        reviewed = [i for i in items if i["score"] < th.block]
        if len(reviewed) < min_support:
            continue
        low = min(i["score"] for i in reviewed)
        new = round(max(th.review, low), 4)
        if new >= th.block:
            continue
        drafts.append(
            {
                "title": f"Lower thresholds.block to {new}: {len(reviewed)} confirmed matches on "
                f"{lst}:{entry} only reached REVIEW",
                "patch": {"thresholds.block": new},
                "entries": {entry},
                "evidence": {
                    "pattern": "confirmed_true_match_below_block",
                    "list": lst,
                    "entry_id": entry,
                    "dispositions": len(reviewed),
                    "min_score": low,
                    "screening_ids": sorted({i["screening_id"] for i in reviewed})[:20],
                },
            }
        )
    return drafts


class Governance:
    def __init__(
        self,
        db: Any,
        config: Callable[[], AppConfig],
        *,
        effect: EffectFn | None = None,
        config_path: Path | None = None,
    ) -> None:
        if db is None:
            raise GovernanceError(503, "governance needs a database")
        self.db = db
        self.store = Phase3Store(db)
        self.config = config
        self.effect = effect
        self.config_path = config_path

    def _tenant(self, tenant_id: str) -> TenantConfig:
        t = self.config().tenant(tenant_id)
        if t is None:
            raise GovernanceError(404, "unknown tenant")
        return t

    def _create(
        self,
        tenant: TenantConfig,
        *,
        kind: str,
        source: str,
        title: str,
        patch: dict[str, Any],
        evidence: dict[str, Any],
        effect: dict[str, Any],
        sensitivity: str,
        labels: list[str],
        diff_text: str,
        created_by: str,
    ) -> dict[str, Any] | None:
        fp = _fingerprint(tenant.tenant_id, kind, patch, evidence.get("signature"))
        if self.store.find_open_proposal(tenant.tenant_id, fp) is not None:
            return None
        now = datetime.now(UTC)
        pid = f"prp_{uuid.uuid4().hex[:20]}"
        row = {
            "proposal_id": pid,
            "tenant_id": tenant.tenant_id,
            "kind": kind,
            "source": source,
            "fingerprint": fp,
            "title": title,
            "status": "pending",
            "sensitivity": sensitivity,
            "labels_json": json.dumps(labels),
            "patch_json": json.dumps(patch, sort_keys=True),
            "diff_text": diff_text,
            "evidence_json": json.dumps(evidence, sort_keys=True, default=str),
            "effect_json": json.dumps(effect, sort_keys=True, default=str),
            "approvals_json": "[]",
            "created_by": created_by,
            "created_at": now,
            "updated_at": now,
        }
        return self.store.add_proposal(
            row, {"kind": kind, "sensitivity": sensitivity, "labels": labels, "patch": patch}
        )

    # ------------------------------------------------------------------ rule mining
    def run_rule_mining(self, tenant_id: str) -> list[dict[str, Any]]:
        from swift_screening.storage.db import Phase2Store

        tenant = self._tenant(tenant_id)
        rows = Phase2Store(self.db).list_feedback(tenant_id, limit=100_000)
        feedback = [{**r, "pair": json.loads(r["pair_json"])} for r in rows]
        created = []
        for d in mine(feedback, tenant):
            new = patch_tenant(tenant, d["patch"])
            changes = classify(tenant, new)
            direction = overall(changes)
            labels = [LOWERING_LABEL] if direction == "lowering" else []
            labels.append(
                "needs_compliance_approval" if direction == "lowering" else "normal_review"
            )
            effect = self.effect(tenant, new, d["entries"]) if self.effect else {}
            p = self._create(
                tenant,
                kind="config_patch",
                source="rule_mining",
                title=d["title"],
                patch=d["patch"],
                evidence={**d["evidence"], "changes": [c.as_dict() for c in changes]},
                effect=effect,
                sensitivity=direction,
                labels=labels,
                diff_text=yaml_diff(tenant, d["patch"]),
                created_by=AGENT_ID,
            )
            if p is not None:
                created.append(p)
        return created

    # ------------------------------------------------------------------ parser agent (M.7)
    def run_parser_agent(self, tenant_id: str, *, min_cluster: int = 2) -> list[dict[str, Any]]:
        tenant = self._tenant(tenant_id)
        clusters: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for dlq_id in self.store.dlq_open_ids(tenant_id):
            row = self.store.dlq_get(tenant_id, dlq_id)
            if row is None or row["reason"] != "PARSE_FAILED":
                continue
            clusters[f"{row['fmt']}|{error_signature(row.get('error') or '')}"].append(row)
        created = []
        for signature, rows in sorted(clusters.items()):
            if len(rows) < min_cluster:
                continue
            fmt = rows[0]["fmt"]
            samples = [mask(r["body"]) for r in rows[:5] if r.get("body")]
            evidence = {
                "signature": signature,
                "messages": len(rows),
                "dlq_ids": [r["dlq_id"] for r in rows][:50],
                "masked_samples": samples,
                "test_skeleton": make_test_skeleton(signature, fmt, samples[:1]),
            }
            p = self._create(
                tenant,
                kind="parser_patch",
                source="parser_agent",
                title=f"Parser fix needed: {len(rows)} {fmt} messages fail with {signature}",
                patch={},
                evidence=evidence,
                effect={"note": "run the full suite on the PR; recall must stay 100%"},
                sensitivity="neutral",
                labels=["pr_required", "no_runtime_change"],
                diff_text="",
                created_by=PARSER_AGENT_ID,
            )
            if p is not None:
                created.append(p)
        return created

    # ------------------------------------------------------------------ review queue
    def review(
        self, tenant_id: str, proposal_id: str, *, reviewer_id: str, approve: bool, reason: str
    ) -> dict[str, Any]:
        tenant = self._tenant(tenant_id)
        p = self.store.get_proposal(tenant_id, proposal_id)
        if p is None:
            raise GovernanceError(404, "not found")
        if p["status"] != "pending":
            raise GovernanceError(409, f"proposal is {p['status']}, not pending")
        if len(reason.strip()) < 3:
            raise GovernanceError(422, "a reason is required")
        if reviewer_id == p["created_by"]:
            raise GovernanceError(409, "four-eyes: the author cannot review its own proposal")
        lowering = LOWERING_LABEL in p["labels"]
        compliance = reviewer_id in tenant.governance.compliance_approvers
        if approve and lowering and not compliance:
            raise GovernanceError(403, "sensitivity-lowering proposals need a compliance approver")
        approval = {
            "reviewer_id": reviewer_id,
            "approve": approve,
            "reason": reason,
            "role": "compliance" if compliance else "reviewer",
            "at": datetime.now(UTC).isoformat(),
        }
        updated = self.store.update_proposal(
            tenant_id,
            proposal_id,
            expect_status={"pending"},
            changes={
                "status": "approved" if approve else "rejected",
                "approvals_json": json.dumps([*p["approvals"], approval]),
            },
            audit_event="proposal_approved" if approve else "proposal_rejected",
            audit_payload=approval,
            now=datetime.now(UTC),
        )
        if updated is None:
            raise GovernanceError(409, "proposal changed concurrently")
        return updated

    def apply(self, tenant_id: str, proposal_id: str, *, applied_by: str) -> dict[str, Any]:
        """Turn an approved config proposal into a patched config file text. Refused without the
        compliance approval record for sensitivity-lowering proposals."""
        tenant = self._tenant(tenant_id)
        p = self.store.get_proposal(tenant_id, proposal_id)
        if p is None:
            raise GovernanceError(404, "not found")
        if p["kind"] != "config_patch":
            raise GovernanceError(
                409,
                f"{p['kind']} proposals are never applied at runtime: open a pull request and "
                "let CI run the full suite",
            )
        if p["status"] != "approved":
            raise GovernanceError(409, f"proposal is {p['status']}; approval required first")
        approvals = self.store.audit_events(
            tenant_id=tenant_id, event_type="proposal_approved", ref_id=proposal_id
        )
        if LOWERING_LABEL in p["labels"]:
            ok = [
                a
                for a in approvals
                if a["payload"].get("role") == "compliance"
                and a["payload"].get("reviewer_id") in tenant.governance.compliance_approvers
            ]
            if not ok:
                raise GovernanceError(
                    409, "no compliance approval record in the audit log for this proposal"
                )
            approver = ok[-1]["payload"]["reviewer_id"]
        else:
            if not approvals:
                raise GovernanceError(409, "no approval record in the audit log")
            approver = approvals[-1]["payload"]["reviewer_id"]
        new = patch_tenant(tenant, p["patch"])
        config_text = None
        if self.config_path is not None and self.config_path.is_file():
            config_text = patched_config_file(self.config_path, tenant_id, p["patch"])
        now = datetime.now(UTC)
        if LOWERING_LABEL in p["labels"]:
            # The approval that lets the config reload accept this exact version.
            self.db.append_audit(
                tenant_id,
                "config_approved",
                new.config_version,
                {
                    "config_version": new.config_version,
                    "approver_id": approver,
                    "reason": f"proposal {proposal_id}",
                    "proposal_id": proposal_id,
                },
            )
        updated = self.store.update_proposal(
            tenant_id,
            proposal_id,
            expect_status={"approved"},
            changes={"status": "applied", "applied_config_version": new.config_version},
            audit_event="proposal_applied",
            audit_payload={"applied_by": applied_by, "config_version": new.config_version},
            now=now,
        )
        if updated is None:
            raise GovernanceError(409, "proposal changed concurrently")
        return {
            "proposal": updated,
            "config_version": new.config_version,
            "patched_config": config_text,
            "next_step": "deploy the patched config; the config reload accepts this version",
        }


def patched_config_file(path: Path, tenant_id: str, patch: dict[str, Any]) -> str:
    """The tenant YAML with the patch applied to one tenant (other tenants untouched)."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    for t in raw.get("tenants", []):
        if t.get("tenant_id") != tenant_id:
            continue
        for dotted, value in patch.items():
            node = t
            keys = dotted.split(".")
            for k in keys[:-1]:
                if k not in node:
                    # inherit the defaults section's block so only the patched key changes
                    node[k] = dict((raw.get("defaults") or {}).get(k, {}))
                node = node[k]
            node[keys[-1]] = value
    return yaml.safe_dump(raw, sort_keys=False, allow_unicode=True)


# ---------------------------------------------------------------------- parser agent helpers
_DIGITS = re.compile(r"\d+")
_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")


def error_signature(error: str) -> str:
    sig = _QUOTED.sub("'?'", error)
    sig = _DIGITS.sub("#", sig)
    return sig.strip()[:160] or "unknown"


_MT_TAG = re.compile(r"(:\d{2}[A-Z]?:)")


def _mask_chars(text: str) -> str:
    return re.sub(r"\d", "9", re.sub(r"[A-Za-z]", "x", text))


def mask(body: str | None) -> str:
    """Keep the message *structure* (block markers, field tags, XML tags, line lengths) and
    replace every letter with x and every digit with 9: a reproducible sample without payment
    data, safe to attach to a pull request."""
    if not body:
        return ""
    if body.lstrip().startswith("<"):
        text = re.sub(r">([^<]+)<", lambda m: ">" + _mask_chars(m.group(1)) + "<", body)
        text = re.sub(
            r'(\s(?!xmlns)[\w:]+)="([^"]*)"',
            lambda m: f'{m.group(1)}="{_mask_chars(m.group(2))}"',
            text,
        )
        return text[:4000]
    out = []
    for part in _MT_TAG.split(body):
        if _MT_TAG.fullmatch(part):
            out.append(part)
        else:
            out.append(
                re.sub(
                    r"(\{\d:)|[A-Za-z]|\d",
                    lambda m: m.group(1) or ("x" if m.group(0).isalpha() else "9"),
                    part,
                )
            )
    return "".join(out)[:4000]


def make_test_skeleton(signature: str, fmt: str, samples: list[str]) -> str:
    sample = samples[0] if samples else ""
    fn = "screen_mx" if fmt == "MX" else "screen_mt"
    return (
        "# Generated by the parser agent. Add to tests/corpus or tests/unit in the fix PR.\n"
        f"# Cluster: {signature}\n"
        "import pytest\n\n"
        f"SAMPLE = {sample!r}\n\n\n"
        '@pytest.mark.scenario("M.7")\n'
        "def test_cluster_is_parsed(service, tenant):\n"
        f"    r = service.{fn}(SAMPLE, tenant)\n"
        "    assert 'PARSE_FAILED' not in r.reason_codes  # fails until the parser is fixed\n"
    )
