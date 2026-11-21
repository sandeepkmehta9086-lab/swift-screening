# ADR-0003: Phase 2 AI layer

Status: proposed (2026-11-21)

## Context

Agent.md Phase 2 asks for better recall on free text and obfuscation, fewer false positives (in
shadow mode), readable explanations and analysts in the loop: LLM providers, an NER/LLM
extractor, a semantic matcher, a precision scorer, an LLM explainer with an evidence guard, case
management, feedback, a batch API and an MT<->MX translation check (scenarios C.15-C.24,
D.9-D.12, G.1-G.10, J.1-J.6, K.1-K.4).

Constraints that shaped every decision: the deterministic recall layer is permanent (prime
directive 3); every failure is fail-closed (2); LLMs explain evidence, never invent it (7);
nothing makes itself less strict on its own (8); no payment data leaves the deployment unless a
tenant opts in; and the Phase 1 flow must not change for existing tenants.

## Decisions

### Off by default, per tenant
All Phase 2 features live in new tenant sections (`llm`, `semantic`, `scorer`, `cases`, `batch`,
`translation`). Defaults keep every Phase 1 tenant's behaviour **and `config_version`** identical:
sections that hold their defaults are left out of the config hash, and the webhook secret is
never part of it. Results gain only additive fields (`ai`, `truncation_findings`,
`Hit.shadow_score`); Phase 1 tenants get `ai: null`. The example config adds a separate
`demo-ai` tenant instead of changing `demo`. Alerts (`cases.enabled`) are on for every tenant
with a database: they are written in the same transaction as the result and its audit row and do
not change the response.

### LLM providers (`llm/`)
`NullLLMProvider` (default), `AnthropicProvider` (official `anthropic` SDK, optional extra
`llm`, default model `claude-opus-5-5`, low effort, server-side refusal fallback),
`OpenAICompatibleProvider` (vLLM, Ollama, LiteLLM; internal when the host is loopback/private),
`LocalHeuristicProvider` (offline deterministic stand-in for demos and Postman), and
`ScriptedLLMProvider` (tests). `ResilientLLM` wraps any provider with one overall time budget,
bounded retries and a circuit breaker, and never logs prompts or completions. Prompts are
versioned files (`llm/prompts/<name>.<version>.txt`); `prompt_version` is recorded on results and
in audit rows. An `external` provider is never called unless the tenant sets
`llm.allow_external: true` (asserted in tests, G.10).

### NER extractor (`extraction/ner.py`)
Runs *after* and *in addition to* the rules extractor; its subjects are appended, so it can only
add candidates. Payment text is sent as delimited data with `</data>` neutralised; every entity
must satisfy `source[start:end] == text` or it is rejected (G.2); malformed JSON is retried once,
then rules-only (G.3); timeout / provider down -> rules-only plus `LLM_UNAVAILABLE_FREE_TEXT`,
and REVIEW if the tenant sets `unavailable_action: hold` (G.4). Instruction-like text is flagged
`PROMPT_INJECTION_SUSPECTED`, which never changes a decision by itself (G.5).

### Semantic matcher (`matching/semantic.py`)
Interfaces `Embedder` / `VectorIndex` with a shipped `ConceptEmbedder`: a sparse, deterministic
embedding where translation-equivalent words (reviewable glossary of stems, e.g.
`promyshlenn -> industrial`, `moskv -> moscow`) collapse to one concept and other words add
canonical forms and character trigrams; retrieval requires a shared *distinctive* concept, so
generic words alone never match. Organisation acronyms are matched whole-field only. Semantic
hits are scored **exactly at the review threshold**: they open a REVIEW, never an automatic
BLOCK, and are merged with `merge_hits`, which can only add hits or keep the higher score.

*Not done*: a dense multilingual model (sentence-transformers) and pgvector/Qdrant. They plug in
behind the same interfaces; the dependency and its data-egress/hosting implications need a
decision first (Agent.md section 8: ask before adding such dependencies).

### Precision scorer (`matching/scorer.py`, shadow only)
Calibrated logistic regression (pure Python, isotonic calibration) over 24 features: the
deterministic score and methods, token coverage, transliteration / phonetic agreement, DOB /
country / party-type agreement, list type, alias kind, field role and provenance. Shipped as JSON
(`matching/models/precision-scorer-v1.json`) and trained by `tools/train_scorer.py` on a
**generated synthetic watchlist** (invented people and companies with DOBs and countries), split
by entry so the evaluation uses unseen entries. Incidental collisions between synthetic names are
excluded from training (the syllable generator makes them unrealistically frequent and they
taught the model to distrust missing-middle-name matches).

Evaluation recorded in the model file (`suppress_below = 0.25`):

| Set | FP alerts | would-suppress | must-hit positives | lost |
|---|---|---|---|---|
| Held-out synthetic entries | 976 | 948 (97.1%) | 5,316 | 0 |
| Fixture recall benchmark | 0 | - | 2,066 | 0 |

The synthetic namesakes have a conflicting DOB by construction, so they are easy to separate;
**the real false-positive reduction must be measured from shadow scores against analyst
dispositions** before anyone proposes using the scorer for decisions. In Phase 2 the score is
only shown (`shadow_score`, `ai.shadow_would_suppress`). Any future active use goes through
`adapters.apply_scorer`, which keeps recall-floor hits at or above the floor (G.7). Note: that
guard allows an active scorer to lower a BLOCK to REVIEW (never below REVIEW); whether that is
acceptable is a governance decision for Phase 3.

### Explanations (`decision/llm_explain.py`)
On demand (`POST /v1/results/{id}/explain`), from structured evidence only (no input values in
stateless mode). The output is validated after generation: hit IDs, list/entry/rule IDs, field
paths, quoted values, scores and decision words must all come from the evidence; otherwise the
deterministic template is returned with `rejected_reason` (G.9: 100% of seeded hallucinations
rejected in tests). The decision never comes from the LLM.

### Case management and feedback (`cases/`, `/ui`)
One alert per REVIEW/BLOCK result. Dispositions require a reason and analyst ID; a false positive
on a BLOCK, or on a hit at/above `cases.four_eyes_min_score` (default: block threshold), goes to
`pending_approval` and needs a *different* analyst (J.3/J.4). Closing writes labelled pairs to
`feedback` (J.5); open alerts past `sla_hours` are flagged (J.6). Every transition writes an
audit row (new event types `disposition`, `four_eyes_approval`, `four_eyes_rejection`,
`feedback`, `explanation`) in the same transaction; the screening audit payload and hash chain
are unchanged, and reasons are stored as SHA-256 in the audit log. Analyst IDs are asserted by
the caller (API keys are per tenant); bind them to SSO identities before production use.

### Batch API (`batch/`)
`POST /v1/screen/batch` -> 202 + job ID; a thread-pool worker screens each item through the
normal path (own result, audit row, alert). Invalid items get REVIEW / `PARSE_FAILED` (K.2).
Bodies are held in memory only; jobs interrupted by a restart are marked `failed`. Webhooks are
signed (`X-Swift-Screening-Signature: t=<unix>,v1=HMAC-SHA256(secret, "t.body")`, K.4), retried
with exponential backoff, and the job stays queryable when delivery fails (K.3). Webhook hosts
must be on the tenant allow-list (no SSRF). The in-process queue sits behind the existing
`JobQueue`-style boundary; Redis/arq is the next step for multi-replica deployments.

### MT<->MX translation check
`POST /v1/screen/pair` screens both forms together and reports MT fields that are a truncated
prefix of the MX value (`TRUNCATION_DETECTED`, `truncation_findings`); the untruncated value is
always screened. `translation.truncation_action: hold` forces REVIEW.

## Consequences

- Phase 1 tests (1,352) pass unchanged; the regression suite and the full recall benchmark also
  pass with every AI feature on (`tests/regression/test_regression_ai_layer.py`).
- New reason codes: `LLM_UNAVAILABLE_FREE_TEXT`, `PROMPT_INJECTION_SUSPECTED`,
  `SCORER_UNAVAILABLE`, `TRUNCATION_DETECTED`.
- D.9 (ports) is covered by tenant `embargo_regions`; no port list ships with the example config.
- Open items: dense embeddings + vector DB, Redis queue, SSO-bound analyst identity, measuring the
  scorer on real dispositions, governance decision on active-scorer BLOCK downgrades.
