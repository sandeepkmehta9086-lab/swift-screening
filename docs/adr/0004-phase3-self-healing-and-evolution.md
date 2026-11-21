# ADR-0004: Phase 3 - self-healing and evolution under governance

Status: proposed (2026-11-21). Covers Agent.md section 4, Phase 3, tasks 1-9 and scenarios
L.1-L.14 and M.1-M.8.

## Context

Phase 3's goal is that "the system detects its own failures, recovers safely, and proposes
improvements under governance". The prime directives constrain every design choice: fail closed
(section 0.2), the deterministic recall layer is permanent (0.3), the frozen regression suite is
the release gate (0.4), and **nothing makes itself less strict on its own** (0.8).

## Decisions

### 1. Self-healing (task 1)

* One `CircuitBreaker` (`health/breaker.py`) for every dependency: closed -> open after N
  consecutive failures -> half-open after a cooldown admitting **exactly one** probe -> closed on
  success / open again on failure. State and transitions are Prometheus metrics
  (`swift_screening_breaker_state`, `..._transitions_total`). The Phase 2 LLM breaker is now this
  breaker (same constructor; behaviour change: half-open admits one probe instead of all calls).
* Fallback chain, all with a reason code and an ops alert:

  | Dependency | Fallback | Decision effect |
  |---|---|---|
  | database | API 503 + `Retry-After` (unchanged) | never an un-audited result |
  | candidate index | `INDEX_UNAVAILABLE`, REVIEW | no PASS (L.2) |
  | semantic matcher | deterministic layer only, `SEMANTIC_UNAVAILABLE` | flag (L.3) |
  | precision scorer | deterministic only, `SCORER_UNAVAILABLE` | none: shadow only (L.4) |
  | OPA policy engine | Python engine decides, at least REVIEW, `POLICY_ENGINE_UNAVAILABLE` | no PASS |
  | latency budget | `TIMEOUT`, REVIEW (unchanged) | no PASS (L.8) |

  Interpretation of the exit gate "no PASS during a fault": faults in **required** dependencies
  (DB, index, lists, policy, latency) never yield PASS. The semantic matcher and the scorer are
  *additive* layers; L.3 and L.4 specify "fuzzy-only" / "fallback to deterministic", i.e. the
  Phase 1 baseline, which may PASS a clean message. Listed names are still caught through the
  deterministic layer (tested). A tenant that wants a hold there can be given an
  `unavailable_action` like `llm.unavailable_action` later; it was not added now because adding a
  field to an existing Phase 2 section changes `config_version` for tenants that configure it.
* Dead-letter queue (L.9): every message whose result carries `PARSE_FAILED`, `INTERNAL_ERROR` or
  `TIMEOUT` is recorded per (tenant, format, input hash) with an attempt counter (idempotent
  replays of the same bytes count). At `dlq.alert_after` attempts a `DLQ_POISON_MESSAGE` alert is
  raised. Replay (`POST /v1/dlq/{id}/replay`, `swift-screening dlq replay`) screens it again with a
  fresh idempotency key; it is resolved when the new result has none of those reasons.
* Idempotency stays keyed on input hash + tenant + `config_version` + list versions + engine
  version (it already was); batch resume uses the same key (L.5).
* Batch jobs survive a worker crash (L.5): unscreened items are kept in `batch_payloads` and
  deleted as each is screened; on restart the job resumes, items already screened before the crash
  are found by idempotency key, so no result or audit row is written twice.

### 2. Bodies at rest - a deliberate, bounded exception

Phase 1 stores no message bodies. Replay and resume are impossible without them, so two places now
hold a raw body **temporarily**: a DLQ entry (dropped on resolution, on `dlq purge` /
`dlq.retention_days`, configurable off with `dlq.store_body: false`) and an unscreened batch item
(dropped as soon as it is screened). Stateless/public tenants never store either (I.3 still holds;
tested). **Please confirm this trade-off.**

### 3. List freshness guards (task 2)

* `ListRefresher` (`SWIFT_SCREENING_LIST_SOURCES` YAML, `SWIFT_SCREENING_LIST_REFRESH_MINUTES`)
  refreshes sources on a schedule; `refresh_list` already retries with exponential backoff and
  keeps the last good snapshot. Failures, rejected shrinks, SLA breaches and clock skew raise
  alerts. A list shared by tenants is held to the strictest SLA.
* Shrink guard (L.7): a rejected snapshot is now kept as *pending*; `swift-screening lists
  approve|reject --approver --reason` applies or discards it. The approver must be a configured
  compliance approver; the decision is written to the audit log.
* Clock skew (L.11): a refresh or publisher timestamp in the future marks the list stale
  (`clock_skew: true`), and within a process the age is also tracked on the monotonic clock, so a
  wall clock moving backwards cannot make a list look fresh.
* Huge lists (L.13): downloads are streamed and capped (512 MB); parsing already streams records.

### 4. Champion/challenger (task 3)

* `evolution/registry.py`: a **file-based** registry (versions, champion, challenger, previous
  champions, reports, history) instead of MLflow - no new dependency or service. The layout maps
  onto MLflow's model registry (versions + aliases + run artifacts) so it can be swapped later.
* Gates (`evolution/gates.py`): a model is judged on what it *would* suppress if it acted:
  (a) no frozen regression case and no fixture-benchmark must-hit may fall below
  `suppress_below`; (b) held-out benchmark recall >= champion; (c) sign-off. Promotion requires a
  passing report for the exact artifact (sha256), an approver from the compliance approvers who
  did not register the version, and a reason. Refusals are audited. `models rollback` restores the
  previous champion; `models nightly` (scheduled in CI) rolls back automatically (M.4).
* Prompts (M.8) use the same registry kind `prompt`: a gate report (the regression command's exit
  code) plus sign-off before a version becomes champion; CI blocks a changed prompt file without an
  approval record.
* The challenger is scored in shadow next to the champion (`challenger_score` per hit,
  `ai.challenger_version`).

### 5. Drift (task 4)

Pure-Python drift over stored results per corridor (`ScreeningResult.corridor`, new optional field:
debtor -> creditor country, falling back to agent BIC countries) and per message type: alert-rate
ratio, PSI of the risk-score distribution, Jensen-Shannon distance of the hit mix. Evidently was
not added (heavy dependency, slow network); the report keeps its windows/metrics so an Evidently
report can be generated from the same data. Scorer auto-rollback is driven by the nightly
regression run (section 4).

### 6. Rule mining, parser agent and the review queue (tasks 5, 6)

* Proposals only. Rule mining reads dispositions: repeated false positives on one entry ->
  raise a threshold (**`sensitivity_lowering`**); repeated confirmed matches that only reached
  REVIEW -> lower the block threshold (more sensitive, normal review). Every proposal carries a
  YAML diff, evidence and the expected effect (frozen-regression recall and an entry-restricted
  benchmark, before/after).
* `evolution/sensitivity.py` classifies any config change; unknown effects count as lowering
  (Agent.md section 8).
* Review: authors cannot review their own proposal; lowering proposals need a tenant compliance
  approver. **Apply** refuses unless the approval is present *in the audit log* (not just a status
  flag), produces the patched config text and records `config_approved` for the new
  `config_version`. It never edits the running config.
* The parser agent clusters dead-lettered parse failures by error signature and writes a
  `parser_patch` proposal (masked samples: letters -> x, digits -> 9, tags kept; a test skeleton;
  `--write` creates a PR bundle). It is labelled `pr_required` and can never be applied at runtime.
  Generating the parser patch itself with an LLM was **not** implemented (no LLM is configured by
  default, and an unreviewed generated patch is exactly what section 0.8 forbids at runtime).

### 7. OPA/Rego (task 7)

`decision/rego/policy.rego` mirrors `decision/policy.py`; `OpaPolicyEngine` queries an OPA server
(`SWIFT_SCREENING_OPA_URL`, tenant `policy.engine: opa`) and fails closed. Name-dependent facts
(`blockable`) are computed in Python and passed as input. The parity test runs the regression suite
and the golden corpus through both engines and requires identical decisions, hit/geo actions and
reason sets; it **runs when an `opa` binary is on PATH** (CI installs it with
`open-policy-agent/setup-opa`) and is skipped otherwise. It was not run on the development machine
(no OPA binary; installing an in-process Rego interpreter was not permitted), so **the Rego policy
is unverified until CI runs it**.

### 8. CI gates (task 8)

`tools/change_gate.py` classifies changed files (code, config, models, rules, prompts, regression)
and runs the gates each needs; sensitivity-lowering config changes, model files and prompt files
need a record in `governance/approvals.yaml` (CODEOWNERS: governance group) by an approver listed in
the *base* config. CI also runs chaos tests, the frozen regression suite (incl. Phase 3 fault
replays) and a nightly model job.

### 9. Config versioning (task 9)

`ConfigManager` records every active tenant config as a signed version (HMAC-SHA256,
`SWIFT_SCREENING_CONFIG_SIGNING_KEY`; a development key reported as `key_id=dev-unsigned`
otherwise) in `config_versions` + the audit log; `config verify` detects tampering. Reload
(`SWIFT_SCREENING_CONFIG_RELOAD_SECONDS` file watch) keeps the last good config on an invalid file
and refuses a sensitivity-lowering change without a compliance approval for that exact new
`config_version` (approvers come from the *active* config). Results keep referencing
`config_version`.

## Compatibility

* New tables only (`ops_events`, `dlq_messages`, `governance_proposals`, `config_versions`,
  `batch_payloads`, `batch_job_meta`); no existing table changes.
* New tenant sections (`dlq`, `governance`, `drift`, `policy`) are excluded from `config_version`
  while at defaults: existing tenants keep their versions and idempotency keys.
* New result fields are optional (`corridor`, `degraded`, `hits[].challenger_score`,
  `ai.challenger_version`); new reason codes are additive.
* All Phase 1 and Phase 2 tests and Postman collections pass unchanged (one test's legacy-hash
  helper was taught to exclude the new default sections).

## Open items for a human decision

1. Bodies at rest in DLQ / batch payloads (section 2).
2. Semantic/scorer outages degrade to the deterministic baseline rather than hold (section 1).
3. Approver identities are caller-supplied ids (as Phase 2 analyst ids); bind them to SSO.
4. MLflow and Evidently were replaced by in-repo equivalents (sections 4, 5).
5. Run the OPA parity test (CI) before enabling `policy.engine: opa` anywhere.
