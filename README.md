# swift-screening

Open-source sanctions screening for SWIFT MT and ISO 20022 (MX) payment messages, written in
Python. It parses a payment, pulls out every party, agent, identifier, location and free-text
field, screens them against sanctions / PEP / internal watchlists, and returns
**PASS / REVIEW / BLOCK** with per-hit evidence, an explanation and a full audit trail.

> **Decision support, not a compliance officer.** Deployers remain responsible for their
> sanctions obligations, list licences, thresholds and embargo configuration.

Status: **Phase 1 (deterministic MVP), Phase 2 (AI layer) and Phase 3 (self-healing and
evolution)** of [`swift_screening_roadmap.md`](swift_screening_roadmap.md).
How the project is built and extended is defined in [`Agent.md`](Agent.md).

## What Phase 1 does

| Area | Implemented |
|---|---|
| MT parsing | Blocks 1-5, MT103, MT202, MT202COV (sequence B), party options A/B/C/D/F/K/no-letter, 70/72 codewords, 77B, UETR, PDE/PDM, X-charset and line-limit checks |
| MX parsing | pacs.008, pacs.009 (incl. COV), AppHdr, all agents, ultimate parties, structured/hybrid/unstructured addresses, RmtInf, RgltryRptg; XXE / entity / depth / size protection; XSD validation when XSDs are supplied |
| Lists | OFAC SDN, OFAC Consolidated (non-SDN), UN Consolidated, EU FSF, UK Sanctions List (FCDO) XML connectors; JSON/CSV internal lists; versioned snapshots, diffs, freshness SLA, shrink guard, retry with backoff |
| Matching | Exact IDs (BIC 8/11 incl. branches, LEI, IMO, passport, national ID); fuzzy names robust to typos, reordering, missing/extra names, initials, honorifics, Arabic particles, transliteration variants, Cyrillic/Arabic/CJK scripts, homoglyphs, zero-width characters, spacing/concatenation games, truncation and split lines; names hidden in free text and address lines |
| Geography | Embargoed countries from BIC / IBAN / address / 77B codes; sanctioned regions and countries named in free text (no 2-letter substring false positives) |
| Decisions | Tenant thresholds, PEP/internal/identifier actions, reason codes, fail-closed on parse errors, stale or missing lists, timeouts and internal errors |
| API | `POST /v1/screen/{mt,mx,entity}`, `GET /v1/results/{id}`, `GET /v1/lists/status`, `/healthz`, `/readyz`, `/metrics`; API keys, rate limits, size/content-type limits, idempotency, tenant isolation, public mode (decision only) |
| Audit | Hash-chained append-only audit log with `verify-chain`, stateless mode, retention purge, replay against recorded list versions |

## What Phase 2 adds (AI layer)

Every Phase 2 feature is **off by default and enabled per tenant** (see the `demo-ai` tenant in
`config/tenants.example.yaml`); Phase 1 tenants keep identical results and `config_version`.
Design and evaluation: [ADR-0003](docs/adr/0003-phase2-ai-layer.md).

| Area | Implemented |
|---|---|
| LLM providers | `null` (default), Anthropic (`pip install "swift-screening[llm]"`), any OpenAI-compatible server (vLLM, Ollama), offline `local` demo provider; timeout budget, retries, circuit breaker, versioned prompts; payment data only reaches an external provider if the tenant sets `llm.allow_external: true` |
| Free-text extraction | LLM/NER entities from 70/72/77B/Ustrd/free-format parties, *in addition to* the rules; span-verified (hallucinations rejected), malformed output retried once, rules-only + `LLM_UNAVAILABLE_FREE_TEXT` when the LLM is down, prompt injection flagged (`PROMPT_INJECTION_SUSPECTED`) and treated as data |
| Semantic matching | Translated organisation names (Latin / Cyrillic) and acronyms of listed companies become `semantic` candidates at the review threshold (REVIEW, never auto-BLOCK) |
| Precision scorer | Calibrated model on DOB / country / party-type agreement and match features; **shadow mode only**: `shadow_score` per hit, never changes a decision |
| Explanations | `POST /v1/results/{id}/explain`: LLM explanation validated against the evidence, deterministic template otherwise |
| Case management | Alerts for every REVIEW/BLOCK, dispositions with mandatory reason, four-eyes for BLOCK releases and high-score false positives, SLA escalation flag, minimal UI at `/ui` |
| Feedback | `POST /v1/feedback/{screening_id}`, `GET /v1/feedback`; dispositions also become labelled training pairs |
| Batch | `POST /v1/screen/batch` -> job, `GET /v1/jobs/{id}`; invalid items fail closed; HMAC-signed webhooks with retries and backoff |
| MT<->MX check | `POST /v1/screen/pair`: screens both forms, reports MT truncation (`TRUNCATION_DETECTED`) |

LLM settings (environment): `SWIFT_SCREENING_LLM_PROVIDER` (`null` | `anthropic` |
`openai-compatible` | `local`), `SWIFT_SCREENING_LLM_MODEL`, `SWIFT_SCREENING_LLM_BASE_URL`,
`SWIFT_SCREENING_LLM_API_KEY`, `SWIFT_SCREENING_LLM_EXTERNAL`.

## What Phase 3 adds (self-healing and evolution)

Phase 3 makes the service **detect its own failures, recover safely and propose improvements -
but never make itself less strict on its own**. Every fault in a required dependency ends in a
fail-closed outcome; every change that lowers sensitivity needs a recorded compliance approval.
Nothing changes for existing tenants unless they opt in (new tenant sections are left out of
`config_version` while at their defaults). Design and open questions:
[ADR-0004](docs/adr/0004-phase3-self-healing-and-evolution.md).

### How it works

| Area | What happens |
|---|---|
| **Circuit breakers** (L.10) | One breaker per dependency (candidate index, semantic matcher, scorer, LLM, OPA). After N failures it opens and the fallback is taken at once; after a cooldown exactly **one** probe is let through (half-open); success closes it. States and transitions are Prometheus metrics (`swift_screening_breaker_state`, `swift_screening_breaker_transitions_total`). |
| **Fallback chain** (L.1-L.4, L.8) | Database down -> HTTP 503 + `Retry-After`, never an un-audited result. Candidate index unavailable -> **REVIEW** `INDEX_UNAVAILABLE`. Semantic matcher down -> deterministic (fuzzy) layer only + `SEMANTIC_UNAVAILABLE`. Scorer model corrupt -> deterministic only + `SCORER_UNAVAILABLE` (the service still starts). OPA down -> Python rules decide, at least **REVIEW** + `POLICY_ENGINE_UNAVAILABLE`. Latency budget exceeded -> **REVIEW** `TIMEOUT`. Each result lists what degraded in `degraded`, and an ops alert is raised. |
| **Dead-letter queue** (L.9) | A message that ends in `PARSE_FAILED`, `INTERNAL_ERROR` or `TIMEOUT` is recorded per tenant/format/input hash with an attempt counter; at `dlq.alert_after` attempts a `DLQ_POISON_MESSAGE` alert fires. After a fix, **replay** it (`POST /v1/dlq/{id}/replay` or `swift-screening dlq replay`); it is resolved when it now screens cleanly and its stored body is dropped. Stateless tenants never store a body. |
| **Batch resume** (L.5) | Unscreened batch items are kept until screened; after a worker crash or restart the job resumes. Items screened just before the crash are recognised by their idempotency key, so no result or audit row is written twice. |
| **List freshness** (L.6, L.7, L.11, L.13) | Optional scheduled refresh (`SWIFT_SCREENING_LIST_SOURCES` + `SWIFT_SCREENING_LIST_REFRESH_MINUTES`) with retry/backoff and alerts for failures and SLA breaches; stale lists `flag` or `hold` per tenant. A snapshot that shrinks too much is held as *pending* until a compliance approver runs `lists approve`. Timestamps in the future and a wall clock that jumps back are detected (`clock_skew`). Downloads are streamed and capped at 512 MB. |
| **Safe config reload** (L.12, task 9) | Every active tenant config is recorded as a **signed version** (HMAC, `SWIFT_SCREENING_CONFIG_SIGNING_KEY`); `config verify` detects tampering. With `SWIFT_SCREENING_CONFIG_RELOAD_SECONDS` the file is watched: an invalid file keeps the last good config; a change that **lowers sensitivity** is only applied when a compliance approval exists for that exact new `config_version`. |
| **Replay across versions** (L.14) | `POST /v1/results/{id}/replay` with the original body re-screens against the recorded list versions and reports whether the decision is the same and which engine/config/rule/model versions differ. |
| **Champion/challenger** (M.1, M.2, M.4, M.8) | A model registry (`SWIFT_SCREENING_REGISTRY_DIR`) holds scorer and prompt versions. `models compare` gates a challenger: (a) it may not suppress a single frozen regression case or benchmark must-hit, (b) benchmark recall >= champion; the report also shows the precision gain. `models promote` needs that passing report for the exact artifact plus a sign-off by a compliance approver who did not register it. `models rollback` is one command; `models nightly` rolls back automatically if the champion fails. The challenger is scored in shadow (`challenger_score`). |
| **Drift** (M.3) | Per corridor (`corridor`, e.g. `GB->DE`) and message type: alert-rate ratio (alert when it doubles), risk-score PSI and hit-mix divergence versus a baseline window (`GET /v1/ops/drift`, `swift-screening drift`). |
| **Rule mining** (M.5, M.6) | Reads analyst dispositions and writes **proposals** with a YAML diff, evidence and the expected effect on the frozen suite and benchmark. Repeated false positives -> raise a threshold, labelled `sensitivity_lowering`: only a compliance approver can approve it, and **apply** is refused unless that approval is in the audit log. Confirmed matches that only reached REVIEW -> a more sensitive rule on the normal review path. Apply returns the patched config; it never edits the running service. |
| **Parser agent** (M.7) | Clusters dead-lettered parse failures and writes a `parser_patch` proposal with masked samples (letters -> x, digits -> 9) and a test skeleton. It is `pr_required`: fixes go through a pull request and CI, never into the running service. |
| **OPA/Rego** (task 7) | `decision/rego/policy.rego` mirrors the Python policy; tenants opt in with `policy.engine: opa` + `SWIFT_SCREENING_OPA_URL`. A parity test compares both engines on the regression suite and the corpus (runs where `opa` is installed, e.g. CI). |
| **CI gates** (task 8) | `tools/change_gate.py` classifies a PR's changes (code, config, models, rules, prompts, regression) and runs the matching gates; lowering config changes, models and prompts need a record in `governance/approvals.yaml`. |

New API routes (all need an API key and only show the caller's tenant):
`GET /v1/ops/status`, `GET /v1/ops/alerts`, `GET /v1/ops/drift`, `GET /v1/dlq`,
`POST /v1/dlq/{id}/replay`, `POST /v1/results/{id}/replay`, `GET /v1/governance/proposals[/{id}]`,
`POST /v1/governance/rule-mining/run`, `POST /v1/governance/parser-agent/run`,
`POST /v1/governance/proposals/{id}/review`, `POST /v1/governance/proposals/{id}/apply`,
`GET /v1/models`, `GET /v1/config/versions`, `POST /v1/config/approvals`. `/readyz` also reports
breaker states. New reason codes: `INDEX_UNAVAILABLE`, `SEMANTIC_UNAVAILABLE`,
`POLICY_ENGINE_UNAVAILABLE`.

Phase 3 settings (environment, all optional): `SWIFT_SCREENING_REGISTRY_DIR` (default
`./data/registry`), `SWIFT_SCREENING_LIST_SOURCES`, `SWIFT_SCREENING_LIST_REFRESH_MINUTES` (0 = off),
`SWIFT_SCREENING_CONFIG_RELOAD_SECONDS` (0 = off), `SWIFT_SCREENING_CONFIG_SIGNING_KEY`,
`SWIFT_SCREENING_OPA_URL`. Tenant sections: `dlq`, `governance.compliance_approvers`, `drift`,
`policy.engine` (see the `demo-p3` tenant in `config/tenants.example.yaml`, API key
`demo-p3-key-change-me`, compliance approvers `compliance-officer-1` / `compliance-officer-2`).

### How to test Phase 3

**1. Automated tests** (no server needed):

```bash
uv run pytest tests/chaos -v                          # L.1-L.14: every fault ends fail-closed
uv run pytest tests/integration/test_phase3_evolution.py -v   # M.1-M.8: gates, drift, governance
uv run pytest tests/integration/test_phase3_api.py -v         # HTTP API + live config reload
uv run pytest tests/unit/test_phase3_units.py -v              # breakers, signing, OPA, CLI, CI gate
uv run pytest tests/regression/test_regression_phase3.py -v   # frozen: no frozen case ever PASSes
                                                              # under a fault; no regressing model
make phase3                                           # all of the above
```

`docs/scenarios.md` lists the test(s) for every L.* and M.* scenario. The OPA parity test runs
only when the `opa` binary is on your PATH (CI installs it).

**2. In the browser or Postman.** Start the server (`uv run swift-screening lists load-fixtures`
then `uv run swift-screening serve`) and open <http://127.0.0.1:8080/>. The **swift-screening
(Phase 3)** collection is listed next to Phase 1 and 2; select it, open **Runner** and press
**Run** (35 requests, 116 assertions). It walks through: ops status and breakers, a poison message
landing in the DLQ with an alert and a replay, replaying a stored result with its recorded list
versions, the drift report, three false-positive dispositions turned into a
`sensitivity_lowering` proposal (refused for a non-compliance reviewer, approved by
`compliance-officer-1`, applied once), the parser agent, the model registry, signed config
versions and config approvals. The same file works in Postman
(`postman/swift-screening-phase3.postman_collection.json` + the local environment, which now has
`p3ApiKey`) and headless:

```bash
node tools/run_tester_engine.mjs http://127.0.0.1:8080 \
  postman/swift-screening.local.postman_environment.json \
  postman/swift-screening-phase3.postman_collection.json
```

**3. By hand with curl** (tenant `demo-p3`):

```bash
K="X-API-Key: demo-p3-key-change-me"
curl -s -H "$K" localhost:8080/v1/ops/status | jq '.status, .dependencies'
printf '{4:\n:20:\n:59:/X\nBROKEN\n' > bad.txt
curl -s -H "$K" -H 'Content-Type: text/plain' --data-binary @bad.txt localhost:8080/v1/screen/mt | jq .decision   # REVIEW
curl -s -H "$K" -H 'Content-Type: text/plain' --data-binary @bad.txt localhost:8080/v1/screen/mt >/dev/null       # 2nd attempt
curl -s -H "$K" localhost:8080/v1/dlq | jq '.[0] | {dlq_id, attempts, alerted}'                                     # alerted: true
curl -s -H "$K" 'localhost:8080/v1/ops/alerts?kind=DLQ_POISON_MESSAGE' | jq '.[0].message'
curl -s -H "$K" 'localhost:8080/v1/ops/drift?window_hours=1' | jq '.segments[] | {segment, current}'
```

**4. The governance workflow from the CLI** (same database as the server):

```bash
uv run swift-screening governance mine --tenant demo-p3          # proposals from dispositions
uv run swift-screening governance list --tenant demo-p3 --status pending
uv run swift-screening governance review <proposal_id> --tenant demo-p3 \
    --reviewer compliance-officer-1 --reason "FP pattern confirmed"
uv run swift-screening governance apply <proposal_id> --tenant demo-p3 --by ops --write patched.yaml
uv run swift-screening models status                             # champion = bundled scorer
uv run swift-screening models register my-model.json --version my-v2 --by data-science
uv run swift-screening models compare --version my-v2            # gates (+ --quick for a demo)
uv run swift-screening models promote --version my-v2 --report <report_id> \
    --approver compliance-officer-2 --reason "precision +, recall unchanged"
uv run swift-screening models rollback --by ops --reason "incident"
uv run swift-screening lists pending                             # snapshots held by the shrink guard
uv run swift-screening lists approve --list-id OFAC_SDN --approver compliance-officer-1 --reason "..."
uv run swift-screening config verify                             # signed config versions intact?
uv run swift-screening config diff new-tenants.yaml              # what a change does to sensitivity
uv run swift-screening dlq list --tenant demo-p3 && uv run swift-screening dlq replay --all --tenant demo-p3
uv run swift-screening drift --tenant demo-p3 --alerts
```

**5. Chaos by hand.** Point a tenant at a broken model (`SWIFT_SCREENING_SCORER_MODEL_PATH=broken.json`)
and the server still starts; results carry `SCORER_UNAVAILABLE` and `degraded`. Stop PostgreSQL
under `docker compose` and screening answers 503 (never PASS) until it is back. Edit
`config/tenants.example.yaml` to raise a threshold while the server runs with
`SWIFT_SCREENING_CONFIG_RELOAD_SECONDS=5`: the change is refused (`CONFIG_APPROVAL_REQUIRED` in
`/v1/ops/alerts`) until `POST /v1/config/approvals` records a compliance approval for the new
version.

## Quick start

```bash
uv sync
uv run swift-screening demo                  # loads fictional fixture lists, screens samples
uv run swift-screening serve                 # http://127.0.0.1:8080/ (API tester), /docs

curl -s -X POST localhost:8080/v1/screen/mt \
  -H "X-API-Key: demo-key-change-me" -H "Content-Type: text/plain" \
  --data-binary @message.txt
```

With Docker (API + PostgreSQL): `docker compose up --build`
(set `SWIFT_SCREENING_PORT=18080` if host port 8080 is taken).
Full-stack test: `make e2e` (builds, starts, runs `tests/e2e`, verifies the audit chain, stops).

Load real lists (check each source's licence and current format first, see Agent.md section 9):

```bash
uv run swift-screening lists load --format ofac            # default OFAC URL
uv run swift-screening lists load --format un
uv run swift-screening lists load --format eu
uv run swift-screening lists load --format uk                  # FCDO UK Sanctions List
uv run swift-screening lists load --format ofac-consolidated   # OFAC non-SDN lists
uv run swift-screening lists load --format csv --list-id MYBANK_INTERNAL --list-type internal --source internal.csv
```

Then enable those list ids (`OFAC_SDN`, `OFAC_CONSOLIDATED`, `UN_CONSOLIDATED`, `EU_FSF`,
`UK_SANCTIONS`, ...) for your tenant in `config/tenants.example.yaml`. An enabled list that is
not loaded forces REVIEW on every message (fail closed). The OFSI Consolidated List closed on
28 Jan 2026; use `--format uk` for UK designations (see
[ADR-0002](docs/adr/0002-uk-and-ofac-consolidated-connectors.md)).

## Testing

```bash
make test        # unit, integration, contract, property, regression, benchmark (coverage >= 90%)
make perf        # p95 latency gate with 50,000 list entries; verify-chain on 10,000 messages
make lint type   # ruff + mypy --strict
make train-scorer  # retrain + evaluate the Phase 2 precision scorer (governed change)
make postman     # rebuild the Phase 2 Postman collection
```

**Browser API tester:** open <http://127.0.0.1:8080/> while the server runs. It loads both
Postman collections and the environment from `postman/` and works like Postman in the browser:
pick a request, edit the URL, query params, auth, headers, body (MT text, MX XML, JSON; beautify or
load from file) and its pre-request/test scripts, press Send and see the response, headers and test
results; or open **Runner** to run a collection, a folder or everything (same 61 + 144 assertions
as newman), with delay, stop-on-failure and JSON export. **Environments & variables** edits the
environment (`baseUrl`, `apiKey`, `aiApiKey`), collection and global variables; you can import or
export Postman environment/collection files. Edits are kept in that browser's local storage
("Reset" restores the collection's request). The page shows the environment's API keys, so set
`SWIFT_SCREENING_API_TESTER=false` in production; `SWIFT_SCREENING_POSTMAN_DIR` points at another
folder. `node tools/run_tester_engine.mjs <baseUrl> <env.json> <collection.json>...` runs the
page's engine headless (used by `tests/integration/test_api_tester.py`).

Postman: import `postman/swift-screening.postman_collection.json` (Phase 1),
`postman/swift-screening-phase2.postman_collection.json` (Phase 2) and
`postman/swift-screening-phase3.postman_collection.json` (Phase 3) with
`postman/swift-screening.local.postman_environment.json`; the workspace-format folders are under
`postman/collections/`. Without Postman/newman:
`node tools/run_postman_collection.mjs <collection.json> <environment.json> http://127.0.0.1:8080`.

| Suite | What it proves |
|---|---|
| `tests/unit` | Parser rules (A.*, B.*), normalisation, similarity, index retrieval, geo, policy, list connectors |
| `tests/integration` | End-to-end scenarios (C.*, D.*, E.*), API behaviour (H.*), audit and data protection (I.*), CLI |
| `tests/regression` | **Frozen** known-hit suite (must stay 100%) + generated recall benchmark: every list name x 17 obfuscations x 8 fields, plus random and hard negatives |
| `tests/property` | Hypothesis fuzzing: parsers never crash, unparseable input never PASSes, listed names in noise are always caught |
| `tests/contract` | Checked-in OpenAPI matches the app; schemathesis fuzzes the app against the checked-in spec (no 5xx, every response documented); every Phase 1, 2 and 3 scenario has a test |
| `tests/perf` | p95 < 150 ms per message at 50k entries; audit chain verified over 10k screened messages |
| `tests/unit/test_golden_corpus.py` | 250 valid + 250 invalid on-disk messages (`tests/corpus`, `make corpus`) |
| `tests/regression/test_public_sample.py` | Recall / false positives on 200 real OFAC SDN entries (public domain), offline |
| `tests/unit/test_llm_layer.py`, `test_ner_extractor.py`, `test_semantic_and_scorer.py`, `test_llm_explain_and_translation.py` | Phase 2 units: providers, resilience, span/JSON/injection guards, semantic, scorer, evidence guard (G.*) |
| `tests/integration/test_phase2_*.py` | Phase 2 end to end: AI screening, Phase 1 parity, fail-safe fallbacks, cases + four-eyes (J.*), batch + webhooks (K.*) |
| `tests/regression/test_regression_ai_layer.py` | Frozen suite and recall benchmark with every AI feature on; adversarial scorer cannot suppress a hit (G.7) |
| `tests/chaos` | Phase 3 fault injection (L.*): DB, index, semantic, scorer, worker crash, stale / shrinking / oversized lists, latency, poison messages, breakers, clock skew, config reload, mixed versions, OPA down - no PASS during a required-dependency fault |
| `tests/integration/test_phase3_*.py` | Phase 3 end to end: champion/challenger gates, nightly rollback, prompt promotion, drift, rule mining + compliance approval, parser agent (M.*), API, live config reload |
| `tests/regression/test_regression_phase3.py` | Frozen: every regression case under an index fault and under stale lists; promotion refuses a model that suppresses any case |
| `tests/e2e` | Running stack (docker compose): API, PostgreSQL audit chain, concurrency (opt-in) |

Scenario coverage is generated into [`docs/scenarios.md`](docs/scenarios.md).

Validated against the live OFAC (SDN + Consolidated) / UN / EU / UK files:
`SWIFT_SCREENING_LIVE_LISTS=1 uv run pytest tests/integration/test_live_lists.py` (opt-in;
downloads ~85 MB). Findings and fixes are in
[`docs/adr/0001-phase1-architecture.md`](docs/adr/0001-phase1-architecture.md) and
[`docs/adr/0002-uk-and-ofac-consolidated-connectors.md`](docs/adr/0002-uk-and-ofac-consolidated-connectors.md).

All test watchlists are **fictional** (`fixtures/lists`). The repository never contains real
payment data.

## Layout

```
src/swift_screening/
  cpm/         canonical payment model + identifier validation
  parsing/     mt/ and mx/ parsers
  extraction/  CPM -> screening subjects (names, text, identifiers, countries)
  lists/       connectors, snapshot store, refresh
  matching/    normalisation, similarity, candidate index, engine, geo rules
  decision/    policy engine, reason codes, explanations (+ LLM evidence guard), result contract
  llm/         LLM providers, resilience wrapper, versioned prompts          (Phase 2)
  cases/       alerts, dispositions, four-eyes, SLA, feedback                (Phase 2)
  batch/       batch worker + signed webhooks                                (Phase 2)
  storage/     results, alerts, feedback, jobs + hash-chained audit log (+ phase3.py tables)
  health/      breakers, ops alerts, fault injection, list refresher / freshness  (Phase 3)
  evolution/   model registry + gates, drift, rule mining, parser agent,
               sensitivity classification                                    (Phase 3)
  config/      tenant config + signed versions and safe reload (versioning.py)
  api/         FastAPI app (+ phase2.py, phase3.py routes, ui.html, API tester)
  synth/       synthetic message generator, obfuscations, benchmark
```

## Licence

Apache 2.0 for the code. Watchlist data carries its own licence terms.

## Run Steps
To stop it: docker compose down keeps the data, docker compose down -v also deletes the test database and
    list snapshots. To run it again: make e2e SWIFT_SCREENING_PORT=18080.
