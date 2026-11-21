"""Build postman/swift-screening-phase3.postman_collection.json (Phase 3 scenarios).

Uses the ``demo-p3`` tenant (``{{p3ApiKey}}``). Every run uses a fresh ``runId`` so messages are
new screenings even against a database that kept earlier runs.

Usage: uv run python tools/build_postman_phase3.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from swift_screening.synth.generator import PartySpec, mt103  # noqa: E402

OUT = ROOT / "postman" / "swift-screening-phase3.postman_collection.json"
POISON = (
    "{1:F01BANKGB2LAXXX0000000000}{2:I103DEUTDEFFXXXXN}{4:\n:20:{{runId}}\n:32A:BROKEN\n"
    ":59:/X\nNO VALID STRUCTURE {{runId}}\n"
)


def with_ref(msg: str, ref: str) -> str:
    """Replace the :20: reference so every run screens a new message."""
    lines = msg.split("\n")
    return "\n".join(f":20:{ref}" if line.startswith(":20:") else line for line in lines)


SANCTIONED_MT = with_ref(
    mt103(beneficiary=PartySpec(name="VLADIMIR SERGEYEVICH KORNILOV"), seed=301), "{{runId}}S"
)


def partial_mt(i: int) -> str:
    return with_ref(
        mt103(beneficiary=PartySpec(name="VLADIMIR KORNILOV"), seed=400 + i), f"{{{{runId}}}}F{i}"
    )


def req(
    name: str,
    method: str,
    path: str,
    tests: list[str],
    *,
    body: str | None = None,
    content_type: str | None = None,
    auth: dict[str, Any] | None = None,
    query: list[tuple[str, str]] | None = None,
    pre: list[str] | None = None,
) -> dict[str, Any]:
    raw_path = path + ("?" + "&".join(f"{k}={v}" for k, v in query) if query else "")
    url: dict[str, Any] = {
        "raw": "{{baseUrl}}" + raw_path,
        "host": ["{{baseUrl}}"],
        "path": [p for p in path.split("/") if p],
    }
    if query:
        url["query"] = [{"key": k, "value": v} for k, v in query]
    r: dict[str, Any] = {"method": method, "header": [], "url": url}
    if content_type:
        r["header"].append({"key": "Content-Type", "value": content_type})
    if body is not None:
        r["body"] = {"mode": "raw", "raw": body}
    if auth is not None:
        r["auth"] = auth
    item: dict[str, Any] = {"name": name, "request": r, "event": []}
    if pre:
        item["event"].append(
            {"listen": "prerequest", "script": {"type": "text/javascript", "exec": pre}}
        )
    item["event"].append({"listen": "test", "script": {"type": "text/javascript", "exec": tests}})
    return item


NOAUTH = {"type": "noauth"}
DEMO_AUTH = {
    "type": "apikey",
    "apikey": [
        {"key": "key", "value": "X-API-Key", "type": "string"},
        {"key": "value", "value": "{{apiKey}}", "type": "string"},
        {"key": "in", "value": "header", "type": "string"},
    ],
}
J = "application/json"


def build() -> dict[str, Any]:
    ops = [
        req(
            "Ops status: dependencies, breakers, lists, models, config",
            "GET",
            "/v1/ops/status",
            [
                "const r = pm.response.json();",
                "pm.test('200', () => pm.response.to.have.status(200));",
                "pm.test('overall status', () => pm.expect(r.status).to.be.oneOf(['ok', 'degraded', 'critical']));",
                "pm.test('database reachable', () => pm.expect(r.dependencies.database).to.eql('ok'));",
                "pm.test('breakers reported', () => pm.expect(r.breakers.map(b => b.name)).to.include('llm'));",
                "pm.test('lists with freshness', () => r.lists.forEach(l => pm.expect(l).to.have.property('stale')));",
                "pm.test('signed config version', () => pm.expect(r.config.config_version).to.match(/^cfg-/));",
                "pm.test('no injected faults', () => pm.expect(r.faults_active).to.eql([]));",
                "// Unique message references per run: identical messages are idempotent replays.",
                "pm.collectionVariables.set('runId', 'P3' + Date.now().toString(36).toUpperCase());",
            ],
        ),
        req(
            "Readiness includes breaker states (no auth)",
            "GET",
            "/readyz",
            [
                "pm.test('200', () => pm.response.to.have.status(200));",
                "pm.test('breakers', () => pm.expect(pm.response.json()).to.have.property('breakers'));",
            ],
            auth=NOAUTH,
        ),
        req(
            "Ops alerts (recent self-healing / governance events)",
            "GET",
            "/v1/ops/alerts",
            [
                "pm.test('200', () => pm.response.to.have.status(200));",
                "pm.test('array of alerts', () => pm.expect(pm.response.json()).to.be.an('array'));",
            ],
            query=[("limit", "50")],
        ),
    ]
    healing = [
        req(
            "L.9 Poison message, attempt 1 (fail closed: REVIEW / PARSE_FAILED)",
            "POST",
            "/v1/screen/mt",
            [
                "const r = pm.response.json();",
                "pm.test('200', () => pm.response.to.have.status(200));",
                "pm.test('never PASS', () => pm.expect(r.decision).to.eql('REVIEW'));",
                "pm.test('PARSE_FAILED', () => pm.expect(r.reason_codes).to.include('PARSE_FAILED'));",
                "pm.collectionVariables.set('poisonScreeningId', r.screening_id);",
            ],
            body=POISON,
            content_type="text/plain",
        ),
        req(
            "L.9 Same poison message again (counted in the DLQ)",
            "POST",
            "/v1/screen/mt",
            [
                "const r = pm.response.json();",
                "pm.test('200', () => pm.response.to.have.status(200));",
                "pm.test('still REVIEW', () => pm.expect(r.decision).to.eql('REVIEW'));",
                "pm.test('idempotent replay of the first attempt', () => pm.expect(r.screening_id).to.eql(pm.collectionVariables.get('poisonScreeningId')));",
            ],
            body=POISON,
            content_type="text/plain",
        ),
        req(
            "L.9 Dead-letter queue lists it (attempts 2, alerted, body never returned)",
            "GET",
            "/v1/dlq",
            [
                "const r = pm.response.json();",
                "pm.test('200', () => pm.response.to.have.status(200));",
                "const e = r.find(x => x.last_screening_id === pm.collectionVariables.get('poisonScreeningId'));",
                "pm.test('entry present', () => pm.expect(e).to.exist);",
                "pm.test('two attempts, poison alert raised', () => { pm.expect(e.attempts).to.be.at.least(2); pm.expect(e.alerted).to.eql(true); });",
                "pm.test('body kept for replay but not exposed', () => { pm.expect(e.has_body).to.eql(true); pm.expect(e).to.not.have.property('body'); });",
                "pm.collectionVariables.set('dlqId', e.dlq_id);",
            ],
            query=[("status", "open")],
        ),
        req(
            "L.9 Replay the DLQ entry (still broken: stays open, never PASS)",
            "POST",
            "/v1/dlq/{{dlqId}}/replay",
            [
                "const r = pm.response.json();",
                "pm.test('200', () => pm.response.to.have.status(200));",
                "pm.test('still open', () => pm.expect(r.dlq.status).to.eql('open'));",
                "pm.test('replayed once more', () => pm.expect(r.dlq.replays).to.be.at.least(1));",
                "pm.test('never PASS', () => pm.expect(r.result.decision).to.not.eql('PASS'));",
            ],
        ),
        req(
            "L.9 Poison-message alert is visible in ops alerts",
            "GET",
            "/v1/ops/alerts",
            [
                "const r = pm.response.json();",
                "pm.test('200', () => pm.response.to.have.status(200));",
                "pm.test('DLQ_POISON_MESSAGE raised', () => pm.expect(r.some(a => a.kind === 'DLQ_POISON_MESSAGE')).to.eql(true));",
            ],
            query=[("kind", "DLQ_POISON_MESSAGE")],
        ),
        req(
            "Unknown DLQ entry (404)",
            "POST",
            "/v1/dlq/dlq_doesnotexist/replay",
            ["pm.test('404', () => pm.response.to.have.status(404));"],
        ),
        req(
            "L.14 Screen MT - sanctioned beneficiary (save id for replay)",
            "POST",
            "/v1/screen/mt",
            [
                "const r = pm.response.json();",
                "pm.test('200', () => pm.response.to.have.status(200));",
                "pm.test('BLOCK', () => pm.expect(r.decision).to.eql('BLOCK'));",
                "pm.test('corridor recorded for drift', () => pm.expect(r.corridor).to.match(/->/));",
                "pm.test('no degraded dependency', () => pm.expect(r.degraded).to.eql([]));",
                "pm.collectionVariables.set('replayScreeningId', r.screening_id);",
            ],
            body=SANCTIONED_MT,
            content_type="text/plain",
        ),
        req(
            "L.14 Replay that result with its recorded list versions (same decision)",
            "POST",
            "/v1/results/{{replayScreeningId}}/replay",
            [
                "const r = pm.response.json();",
                "pm.test('200', () => pm.response.to.have.status(200));",
                "pm.test('same decision', () => pm.expect(r.same_decision).to.eql(true));",
                "pm.test('replayed BLOCK', () => pm.expect(r.replayed.decision).to.eql('BLOCK'));",
                "pm.test('versions recorded on both sides', () => { pm.expect(r.stored.engine_version).to.be.a('string'); pm.expect(r.replayed.config_version).to.match(/^cfg-/); });",
            ],
            body=SANCTIONED_MT,
            content_type="text/plain",
            query=[("format", "MT")],
        ),
        req(
            "L.14 Replay with a different body (422, input hash mismatch)",
            "POST",
            "/v1/results/{{replayScreeningId}}/replay",
            ["pm.test('422', () => pm.response.to.have.status(422));"],
            body="not the original message",
            content_type="text/plain",
        ),
    ]
    drift = [
        req(
            "M.3 Drift report per corridor and message type",
            "GET",
            "/v1/ops/drift",
            [
                "const r = pm.response.json();",
                "pm.test('200', () => pm.response.to.have.status(200));",
                "pm.test('segments', () => pm.expect(r.segments).to.be.an('array'));",
                "pm.test('corridor segments', () => pm.expect(r.segments.some(s => s.segment.startsWith('corridor:'))).to.eql(true));",
                "pm.test('thresholds shown', () => pm.expect(r.thresholds.alert_rate_ratio).to.eql(2));",
            ],
            query=[("window_hours", "1"), ("baseline_hours", "168")],
        )
    ]
    gov: list[dict[str, Any]] = []
    for i in range(1, 4):
        gov.append(
            req(
                f"M.5 Screen namesake {i}/3 (REVIEW on FX-0002)",
                "POST",
                "/v1/screen/mt",
                [
                    "const r = pm.response.json();",
                    "pm.test('200', () => pm.response.to.have.status(200));",
                    "pm.test('REVIEW', () => pm.expect(r.decision).to.eql('REVIEW'));",
                    f"pm.collectionVariables.set('fp{i}', r.screening_id);",
                ],
                body=partial_mt(i),
                content_type="text/plain",
            )
        )
        gov.append(
            req(
                f"M.5 Analyst labels it false positive {i}/3",
                "POST",
                f"/v1/feedback/{{{{fp{i}}}}}",
                ["pm.test('201', () => pm.response.to.have.status(201));"],
                body=json.dumps(
                    {
                        "label": "false_positive",
                        "reason": "namesake, DOB differs",
                        "analyst_id": "analyst-7",
                    }
                ),
                content_type=J,
            )
        )
    gov += [
        req(
            "M.5 Run rule mining (proposals only, nothing changes)",
            "POST",
            "/v1/governance/rule-mining/run",
            [
                "const r = pm.response.json();",
                "pm.test('200', () => pm.response.to.have.status(200));",
                "pm.test('array', () => pm.expect(r).to.be.an('array'));",
                "const p = r.find(x => x.labels.includes('sensitivity_lowering'));",
                "if (p) {",
                "  pm.collectionVariables.set('proposalId', p.proposal_id);",
                "  pm.test('labelled sensitivity_lowering', () => pm.expect(p.sensitivity).to.eql('lowering'));",
                "  pm.test('YAML diff + evidence + expected effect', () => { pm.expect(p.diff_text).to.include('thresholds.review'); pm.expect(p.evidence.dispositions).to.be.at.least(3); pm.expect(p.effect.before.regression_recall).to.eql(1); });",
                "} else { pm.collectionVariables.set('proposalId', ''); }",
            ],
        ),
        req(
            "M.5 Pending proposals (picks one left by an earlier run if needed)",
            "GET",
            "/v1/governance/proposals",
            [
                "const r = pm.response.json();",
                "pm.test('200', () => pm.response.to.have.status(200));",
                "if (!pm.collectionVariables.get('proposalId')) {",
                "  const p = r.find(x => x.labels.includes('sensitivity_lowering'));",
                "  if (p) pm.collectionVariables.set('proposalId', p.proposal_id);",
                "}",
                "pm.test('a sensitivity-lowering proposal is pending', () => pm.expect(pm.collectionVariables.get('proposalId')).to.match(/^prp_/));",
            ],
            query=[("status", "pending")],
        ),
        req(
            "M.5 Apply before approval (409)",
            "POST",
            "/v1/governance/proposals/{{proposalId}}/apply",
            ["pm.test('409', () => pm.response.to.have.status(409));"],
            body=json.dumps({"applied_by": "ops-1"}),
            content_type=J,
        ),
        req(
            "M.5 Approval by a non-compliance reviewer (403)",
            "POST",
            "/v1/governance/proposals/{{proposalId}}/review",
            ["pm.test('403', () => pm.response.to.have.status(403));"],
            body=json.dumps(
                {"reviewer_id": "team-lead-3", "approve": True, "reason": "looks fine"}
            ),
            content_type=J,
        ),
        req(
            "M.5 Approval by a compliance officer",
            "POST",
            "/v1/governance/proposals/{{proposalId}}/review",
            [
                "const r = pm.response.json();",
                "pm.test('200', () => pm.response.to.have.status(200));",
                "pm.test('approved', () => pm.expect(r.status).to.eql('approved'));",
                "pm.test('compliance role recorded', () => pm.expect(r.approvals[r.approvals.length - 1].role).to.eql('compliance'));",
            ],
            body=json.dumps(
                {
                    "reviewer_id": "compliance-officer-1",
                    "approve": True,
                    "reason": "FP pattern confirmed on 3 cases",
                }
            ),
            content_type=J,
        ),
        req(
            "M.5 Apply: patched config + approval record for the new config_version",
            "POST",
            "/v1/governance/proposals/{{proposalId}}/apply",
            [
                "const r = pm.response.json();",
                "pm.test('200', () => pm.response.to.have.status(200));",
                "pm.test('applied', () => pm.expect(r.proposal.status).to.eql('applied'));",
                "pm.test('new config version', () => pm.expect(r.config_version).to.match(/^cfg-/));",
                "pm.test('patched config text', () => pm.expect(r.patched_config).to.include('demo-p3'));",
            ],
            body=json.dumps({"applied_by": "ops-1"}),
            content_type=J,
        ),
        req(
            "M.5 Apply again (409: already applied)",
            "POST",
            "/v1/governance/proposals/{{proposalId}}/apply",
            ["pm.test('409', () => pm.response.to.have.status(409));"],
            body=json.dumps({"applied_by": "ops-1"}),
            content_type=J,
        ),
        req(
            "M.7 Parser agent: clusters of parse failures -> PR-only proposals",
            "POST",
            "/v1/governance/parser-agent/run",
            [
                "const r = pm.response.json();",
                "pm.test('200', () => pm.response.to.have.status(200));",
                "pm.test('PR only, never runtime', () => r.forEach(p => { pm.expect(p.kind).to.eql('parser_patch'); pm.expect(p.labels).to.include('pr_required'); }));",
            ],
        ),
    ]
    governance = [
        req(
            "M.1/M.8 Model registry: champion, challenger, history",
            "GET",
            "/v1/models",
            [
                "const r = pm.response.json();",
                "pm.test('200', () => pm.response.to.have.status(200));",
                "pm.test('scorer and prompt kinds', () => { pm.expect(r).to.have.property('scorer'); pm.expect(r).to.have.property('prompt'); });",
            ],
        ),
        req(
            "Signed config versions (task 9)",
            "GET",
            "/v1/config/versions",
            [
                "const r = pm.response.json();",
                "pm.test('200', () => pm.response.to.have.status(200));",
                "pm.test('active version recorded', () => pm.expect(r.versions.map(v => v.config_version)).to.include(r.active));",
                "pm.test('signatures verify', () => pm.expect(r.signatures.ok).to.eql(true));",
            ],
        ),
        req(
            "Config approval by a non-approver (403)",
            "POST",
            "/v1/config/approvals",
            ["pm.test('403', () => pm.response.to.have.status(403));"],
            body=json.dumps(
                {"config_version": "cfg-000000000000", "approver_id": "dev-9", "reason": "please"}
            ),
            content_type=J,
        ),
        req(
            "Config approval by a compliance officer (201, audited)",
            "POST",
            "/v1/config/approvals",
            [
                "pm.test('201', () => pm.response.to.have.status(201));",
                "pm.test('recorded', () => pm.expect(pm.response.json().approver_id).to.eql('compliance-officer-2'));",
            ],
            body=json.dumps(
                {
                    "config_version": "cfg-000000000000",
                    "approver_id": "compliance-officer-2",
                    "reason": "demo approval",
                }
            ),
            content_type=J,
        ),
    ]
    negative = [
        req(
            "Ops status without API key (401)",
            "GET",
            "/v1/ops/status",
            ["pm.test('401', () => pm.response.to.have.status(401));"],
            auth=NOAUTH,
        ),
        req(
            "Review with wrong content type (415)",
            "POST",
            "/v1/governance/proposals/{{proposalId}}/review",
            ["pm.test('415', () => pm.response.to.have.status(415));"],
            body="approve=true",
            content_type="text/plain",
        ),
        req(
            "Unknown proposal (404)",
            "GET",
            "/v1/governance/proposals/prp_doesnotexist",
            ["pm.test('404', () => pm.response.to.have.status(404));"],
        ),
        req(
            "Another tenant cannot see this tenant's dead letters",
            "GET",
            "/v1/dlq",
            [
                "pm.test('200', () => pm.response.to.have.status(200));",
                "pm.test('none of demo-p3', () => pm.expect(pm.response.json().every(e => e.tenant_id === 'demo')).to.eql(true));",
            ],
            auth=DEMO_AUTH,
            query=[("status", "all")],
        ),
    ]
    return {
        "info": {
            "name": "swift-screening (Phase 3)",
            "description": (
                "Phase 3 - self-healing and evolution: ops status and alerts, dead-letter queue "
                "and replay, result replay across versions, drift, rule-mining proposals with "
                "compliance approval, parser agent, model registry, signed config versions. "
                "Uses the demo-p3 tenant ({{p3ApiKey}}). Regenerate with "
                "`uv run python tools/build_postman_phase3.py`."
            ),
            "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json",
        },
        "auth": {
            "type": "apikey",
            "apikey": [
                {"key": "key", "value": "X-API-Key", "type": "string"},
                {"key": "value", "value": "{{p3ApiKey}}", "type": "string"},
                {"key": "in", "value": "header", "type": "string"},
            ],
        },
        "event": [
            {
                "listen": "test",
                "script": {
                    "type": "text/javascript",
                    "exec": [
                        "pm.test('security headers present', () => {",
                        "  pm.expect(pm.response.headers.get('X-Content-Type-Options')).to.eql('nosniff');",
                        "  pm.expect(pm.response.headers.get('Cache-Control')).to.eql('no-store');",
                        "});",
                    ],
                },
            }
        ],
        "variable": [
            {"key": k, "value": ""}
            for k in (
                "runId",
                "poisonScreeningId",
                "dlqId",
                "replayScreeningId",
                "fp1",
                "fp2",
                "fp3",
                "proposalId",
            )
        ],
        "item": [
            {"name": "0 - Ops", "item": ops},
            {"name": "1 - Self-healing: DLQ and replay", "item": healing},
            {"name": "2 - Drift", "item": drift},
            {"name": "3 - Rule mining and review queue", "item": gov},
            {"name": "4 - Models and signed config", "item": governance},
            {"name": "5 - Negative - security", "item": negative},
        ],
    }


def main() -> int:
    OUT.write_text(json.dumps(build(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
