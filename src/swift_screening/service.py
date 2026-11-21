"""Screening orchestration: parse -> extract -> match -> geo -> policy -> explain -> persist.

Every path out of ``screen_*`` yields a ScreeningResult. Errors never yield PASS: they produce a
fail-closed REVIEW with a reason code (PARSE_FAILED, INTERNAL_ERROR, TIMEOUT, LIST_UNAVAILABLE).
The only exception is storage being unavailable, which raises ``StorageUnavailable`` so the API
can answer 503 instead of returning an un-audited decision.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

import structlog

from swift_screening import __version__
from swift_screening.adapters import NullLLMProvider, PassThroughScorer, apply_scorer
from swift_screening.config.models import AppConfig, TenantConfig
from swift_screening.cpm.models import (
    CPM_VERSION,
    CanonicalPayment,
    Identifier,
    IdentifierType,
    Party,
    PartyRole,
    Provenance,
)
from swift_screening.decision.explain import explain_geo, explain_hit
from swift_screening.decision.models import (
    AiInfo,
    Decision,
    GeoFinding,
    Hit,
    MatchedEntry,
    ParseIssue,
    ScreeningResult,
    TruncationFinding,
)
from swift_screening.decision.policy import RULE_SET_VERSION, PolicyContext
from swift_screening.decision.reason_codes import ReasonCode
from swift_screening.extraction.ner import LLMEntityExtractor
from swift_screening.extraction.subjects import Subject, extract_subjects
from swift_screening.health import alerts as ops
from swift_screening.health.alerts import OpsAlerts
from swift_screening.health.breaker import BreakerOpen, BreakerRegistry
from swift_screening.health.faults import FAULTS
from swift_screening.lists.model import ListSnapshot
from swift_screening.lists.store import ListStore
from swift_screening.llm.base import ResilientLLM
from swift_screening.matching.engine import Matcher, RawHit, merge_hits
from swift_screening.matching.geo import GeoHit, GeoRules
from swift_screening.matching.index import WatchlistIndex
from swift_screening.matching.scorer import ScoringContext, load_scorer
from swift_screening.matching.semantic import Embedder, SemanticIndex, semantic_hits
from swift_screening.observability import metrics
from swift_screening.parsing.errors import ParseError
from swift_screening.parsing.mt.parser import parse_mt
from swift_screening.parsing.mx.parser import parse_mx
from swift_screening.parsing.translate import detect_truncation
from swift_screening.storage.db import Database
from swift_screening.storage.redact import redact_result

if TYPE_CHECKING:
    from swift_screening.interfaces import Scorer

log = structlog.get_logger("swift_screening")
ENGINE_VERSION = f"swift-screening-{__version__}"
Format = Literal["MT", "MX", "ENTITY", "PAIR"]
STATE_TTL_SECONDS = 5.0
# Reasons that make a message a dead-letter candidate (L.9): it could not be screened properly.
DLQ_REASONS = {ReasonCode.PARSE_FAILED, ReasonCode.INTERNAL_ERROR, ReasonCode.TIMEOUT}


class IndexUnavailable(Exception):
    """The candidate index could not be built or used (L.2)."""


@dataclass(slots=True)
class EntityRequest:
    name: str
    country: str | None = None
    date_of_birth: str | None = None
    entity_type: str = "unknown"
    identifiers: list[dict[str, str]] | None = None


@dataclass(slots=True)
class _Extras:
    """Phase 2 additions carried from screening into the result."""

    ai: AiInfo | None = None
    shadow: list[float] | None = None  # aligned with hits
    truncations: list[TruncationFinding] = field(default_factory=list)
    message_type: str | None = None
    challenger: list[float] | None = None  # aligned with hits
    corridor: str | None = None
    degraded: list[str] = field(default_factory=list)


def _ai_enabled(tenant: TenantConfig) -> bool:
    return tenant.llm.extract or tenant.semantic.enabled or tenant.scorer.mode != "off"


class ScreeningService:
    def __init__(
        self,
        store: ListStore,
        config: AppConfig,
        db: Database | None = None,
        *,
        llm: Any = None,
        embedder: Embedder | None = None,
        shadow_scorer: Any = None,
        challenger_scorer: Any = None,
        alerts: OpsAlerts | None = None,
        policy_engines: dict[str, Any] | None = None,
    ) -> None:
        self.store = store
        self.config = config
        self.db = db
        self.scorer: Scorer = PassThroughScorer()
        # Phase 2 AI layer. Every part is optional and off unless the tenant enables it.
        provider = llm if llm is not None else NullLLMProvider()
        self.llm = provider if isinstance(provider, ResilientLLM) else ResilientLLM(provider)
        self.embedder = embedder
        self.shadow_scorer = shadow_scorer
        # Phase 3 self-healing: per-dependency breakers, ops alerts, challenger model.
        self.challenger_scorer = challenger_scorer
        self.alerts = alerts if alerts is not None else OpsAlerts(db)
        self.breakers = BreakerRegistry()
        self.policy_engines: dict[str, Any] = policy_engines or {}
        self._semantic: dict[int, tuple[WatchlistIndex, SemanticIndex]] = {}
        self._index_cache: dict[tuple[tuple[str, str], ...], WatchlistIndex] = {}
        self._versions_cache: dict[str, tuple[float, str | None]] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ lists / index
    def _current_version(self, list_id: str) -> str | None:
        now = time.monotonic()
        cached = self._versions_cache.get(list_id)
        if cached and now - cached[0] < STATE_TTL_SECONDS:
            return cached[1]
        version = self.store.state(list_id).current_version
        self._versions_cache[list_id] = (now, version)
        return version

    def invalidate(self) -> None:
        self._versions_cache.clear()

    def resolve_versions(
        self, tenant: TenantConfig, pinned: dict[str, str] | None = None
    ) -> tuple[dict[str, str], list[str]]:
        versions: dict[str, str] = {}
        missing: list[str] = []
        for list_id in tenant.lists.enabled:
            v = pinned.get(list_id) if pinned is not None else self._current_version(list_id)
            if v is None:
                missing.append(list_id)
            else:
                versions[list_id] = v
        return versions, missing

    def index_for(self, versions: dict[str, str]) -> WatchlistIndex:
        FAULTS.check("index")
        key = tuple(sorted(versions.items()))
        with self._lock:
            idx = self._index_cache.get(key)
            if idx is None:
                snaps: list[ListSnapshot] = [self.store.load(k, v) for k, v in key]
                idx = WatchlistIndex(snaps)
                if len(self._index_cache) >= 4:  # keep a few versions for replays
                    self._index_cache.pop(next(iter(self._index_cache)))
                self._index_cache[key] = idx
            return idx

    def guarded_index(self, versions: dict[str, str]) -> WatchlistIndex:
        """``index_for`` behind the index breaker. Raises ``IndexUnavailable``; the caller holds
        the message for review (L.2) instead of screening against nothing."""
        breaker = self.breakers.get("index", threshold=3, cooldown_s=30.0)
        if not breaker.allow():
            metrics.FALLBACKS.labels("index").inc()
            raise IndexUnavailable("index breaker open")
        try:
            idx = self.index_for(versions)
        except Exception as exc:
            breaker.failure()
            metrics.FALLBACKS.labels("index").inc()
            self.alerts.raise_alert(
                ops.INDEX_UNAVAILABLE,
                f"candidate index unavailable ({type(exc).__name__}); messages held for review",
                key="index",
                severity="critical",
                details={"breaker": breaker.state, "lists": sorted(versions)},
            )
            raise IndexUnavailable(type(exc).__name__) from exc
        breaker.success()
        return idx

    def stale_lists(self, tenant: TenantConfig, versions: dict[str, str]) -> list[str]:
        stale = []
        for list_id in versions:
            st = self.store.status(list_id, tenant.lists.sla_for(list_id))
            metrics.LIST_AGE.labels(list_id).set(st.age_hours or -1)
            if st.stale:
                stale.append(list_id)
        return stale

    # ------------------------------------------------------------------ public API
    def screen_mt(self, raw: str, tenant: TenantConfig, **kw: Any) -> ScreeningResult:
        return self._screen("MT", raw.encode("utf-8", "surrogatepass"), tenant, **kw)

    def screen_mx(self, raw: bytes | str, tenant: TenantConfig, **kw: Any) -> ScreeningResult:
        data = raw.encode("utf-8") if isinstance(raw, str) else raw
        return self._screen("MX", data, tenant, **kw)

    def screen_entity(self, req: EntityRequest, tenant: TenantConfig, **kw: Any) -> ScreeningResult:
        body = json.dumps(dataclasses.asdict(req), sort_keys=True, default=str).encode()
        return self._screen("ENTITY", body, tenant, entity=req, **kw)

    def screen_pair(self, mt: str, mx: str, tenant: TenantConfig, **kw: Any) -> ScreeningResult:
        """MT<->MX translation check: screen both forms of one payment together and report
        MT fields truncated relative to MX (the untruncated MX value is always screened)."""
        body = json.dumps({"mt": mt, "mx": mx}, sort_keys=True).encode()
        return self._screen("PAIR", body, tenant, **kw)

    # ------------------------------------------------------------------ phase 2 helpers
    def semantic_index(self, index: WatchlistIndex) -> SemanticIndex:
        with self._lock:
            cached = self._semantic.get(id(index))
            if cached is not None and cached[0] is index:
                return cached[1]
            sem = SemanticIndex(index, self.embedder)
            if len(self._semantic) >= 4:
                self._semantic.pop(next(iter(self._semantic)))
            self._semantic[id(index)] = (index, sem)
            return sem

    def shadow_scorer_or_default(self) -> Any:
        if self.shadow_scorer is None:
            self.shadow_scorer = load_scorer()
        return self.shadow_scorer

    def fail_closed(
        self, fmt: Format, raw: bytes, tenant: TenantConfig, reason: ReasonCode
    ) -> ScreeningResult:
        """Build + persist a REVIEW result without screening (timeouts, internal errors)."""
        versions, _ = self.resolve_versions(tenant)
        input_hash = hashlib.sha256(raw).hexdigest()
        result = self._result(
            tenant,
            fmt,
            input_hash,
            None,
            [],
            [],
            [],
            versions,
            [],
            PolicyContext(forced_reasons=[reason]),
            None,
            t0=time.perf_counter(),
        )
        self._persist(result, tenant, f"failclosed-{uuid.uuid4().hex}")
        if reason in {ReasonCode.TIMEOUT, ReasonCode.INTERNAL_ERROR}:
            self._dead_letter(result, tenant, fmt, raw, error=reason.value)
        return result

    # ------------------------------------------------------------------ core
    def _screen(
        self,
        fmt: Format,
        raw: bytes,
        tenant: TenantConfig,
        *,
        entity: EntityRequest | None = None,
        list_versions: dict[str, str] | None = None,
        replay_tag: str | None = None,
        dead_letter: bool = True,
    ) -> ScreeningResult:
        t0 = time.perf_counter()
        input_hash = hashlib.sha256(raw).hexdigest()
        versions, missing = self.resolve_versions(tenant, list_versions)
        idem_key = self.idempotency_key(tenant, fmt, input_hash, versions)
        if replay_tag is not None:  # DLQ replay: a fresh screening, never the stored failure
            idem_key = hashlib.sha256(f"{idem_key}|{replay_tag}".encode()).hexdigest()
        if self.db is not None and list_versions is None and replay_tag is None:
            existing = self.db.find_by_idempotency(tenant.tenant_id, idem_key)
            if existing is not None:
                prior = ScreeningResult.model_validate_json(existing)
                prior.idempotent_replay = True
                if dead_letter and set(prior.reason_codes) & {r.value for r in DLQ_REASONS}:
                    self._dead_letter(prior, tenant, fmt, raw)  # counts the repeat (L.9)
                return prior

        try:
            return self._screen_inner(
                fmt,
                raw,
                tenant,
                entity,
                versions,
                missing,
                input_hash,
                idem_key,
                t0,
                pinned=list_versions is not None,
                dead_letter=dead_letter,
            )
        except Exception as exc:
            from swift_screening.storage.db import StorageUnavailable

            if isinstance(exc, StorageUnavailable):
                raise
            log.error(
                "screening_internal_error", error_type=type(exc).__name__, tenant=tenant.tenant_id
            )
            result = self._result(
                tenant,
                fmt,
                input_hash,
                None,
                [],
                [],
                [],
                versions,
                [],
                PolicyContext(forced_reasons=[ReasonCode.INTERNAL_ERROR]),
                None,
                t0=t0,
            )
            self._persist(result, tenant, idem_key + "-err-" + uuid.uuid4().hex[:8])
            if dead_letter and list_versions is None:
                self._dead_letter(result, tenant, fmt, raw, error=type(exc).__name__)
            return result

    def _screen_inner(
        self,
        fmt: Format,
        raw: bytes,
        tenant: TenantConfig,
        entity: EntityRequest | None,
        versions: dict[str, str],
        missing: list[str],
        input_hash: str,
        idem_key: str,
        t0: float,
        *,
        pinned: bool,
        dead_letter: bool = True,
    ) -> ScreeningResult:
        FAULTS.check("screen")
        cpm: CanonicalPayment | None = None
        cpms: list[CanonicalPayment] = []
        issues: list[ParseIssue] = []
        extras = _Extras()
        stateless = tenant.stateless or tenant.public_mode
        if fmt == "ENTITY":
            assert entity is not None
            subjects = entity_subjects(entity)
        elif fmt == "PAIR":
            cpm, cpms, subjects, issues = _parse_pair(raw)
            if len(cpms) == 2:
                found = detect_truncation(cpms[0], cpms[1], stateless=stateless)
                extras.truncations = [
                    TruncationFinding.model_validate(dataclasses.asdict(f)) for f in found
                ]
            extras.message_type = "+".join(c.message_type for c in cpms) or None
        else:
            try:
                cpm = parse_mt(raw.decode("utf-8", "replace")) if fmt == "MT" else parse_mx(raw)
                subjects = extract_subjects(cpm)
                cpms = [cpm]
                issues = [
                    ParseIssue(code=w.code, message=w.message, path=w.path, severity=w.severity)
                    for w in cpm.parse_warnings
                ]
            except ParseError as exc:
                issues = [
                    ParseIssue(
                        code="PARSE_FAILED", message=str(exc), path=exc.path, severity="error"
                    )
                ]
                subjects = _degraded_subjects(raw)

        flags: list[ReasonCode] = []
        forced: list[ReasonCode] = []
        ai = AiInfo() if _ai_enabled(tenant) else None
        if ai is not None and tenant.llm.extract and cpms:
            # NER runs in addition to the rules extractor: its subjects are appended.
            ai.llm_provider = self.llm.name
            extractor = LLMEntityExtractor(self.llm)
            statuses: list[str] = []
            for c in cpms:
                ner = extractor.extract(c, tenant.llm)
                subjects = [*subjects, *ner.subjects]
                statuses.append(ner.status)
                ai.prompt_version = ner.prompt_version
                ai.llm_entities_accepted += ner.accepted
                ai.llm_entities_rejected += ner.rejected
                ai.prompt_injection_suspected |= ner.injection_suspected
            ai.llm_status = _worst_status(statuses)
            if ai.llm_status in {"unavailable", "malformed"}:
                flags.append(ReasonCode.LLM_UNAVAILABLE_FREE_TEXT)
                if tenant.llm.unavailable_action == "hold":
                    forced.append(ReasonCode.LLM_UNAVAILABLE_FREE_TEXT)
            if ai.prompt_injection_suspected:
                flags.append(ReasonCode.PROMPT_INJECTION_SUSPECTED)

        extras.corridor = corridor_of(cpms)
        try:
            index: WatchlistIndex | None = self.guarded_index(versions)
        except IndexUnavailable:
            # L.2: no name matching possible -> hold for review (never PASS). Geo rules and
            # parse checks below still run; the result records what was skipped.
            index = None
            forced.append(ReasonCode.INDEX_UNAVAILABLE)
            extras.degraded.append("index->review")
        hits: list[RawHit] = []
        entries: list[Any] = []
        if index is not None:
            entries = index.entries
            matcher = Matcher(index, tenant.thresholds.review)
            hits, _stats = matcher.screen(subjects)
            if ai is not None and tenant.semantic.enabled:
                hits = self._semantic_guarded(index, subjects, tenant, ai, hits, flags, extras)
            # Precision layer slot: always runs under the recall-floor guard.
            hits = apply_scorer(hits, index.entries, self.scorer, tenant.thresholds.review)
            if ai is not None and tenant.scorer.mode == "shadow":
                ai.scorer_mode = "shadow"
                self._shadow_scores(hits, index, subjects, entity, ai, flags, extras)
        if extras.truncations:
            flags.append(ReasonCode.TRUNCATION_DETECTED)
            if tenant.translation.truncation_action == "hold":
                forced.append(ReasonCode.TRUNCATION_DETECTED)
        extras.ai = ai

        geo = GeoRules(tenant.embargo_countries, tenant.embargo_regions)
        geo_hits = _geo(geo, subjects)

        if versions:
            missing_lists = [m for m in missing if m in tenant.lists.required]
        else:  # nothing loaded at all: never screen "clean" against an empty index
            missing_lists = missing or ["<no lists enabled>"]
        ctx = PolicyContext(
            parse_errors=any(i.severity == "error" for i in issues),
            stale_lists=[] if pinned else self.stale_lists(tenant, versions),
            missing_lists=missing_lists,
            possible_duplicate=any(c.possible_duplicate for c in cpms),
            forced_reasons=forced,
            flags=flags,
        )
        result = self._result(
            tenant,
            fmt,
            input_hash,
            cpm,
            issues,
            hits,
            geo_hits,
            versions,
            entries,
            ctx,
            index,
            t0=t0,
            extras=extras,
        )
        if not pinned:
            self._persist(result, tenant, idem_key)
            if dead_letter:
                errors = "; ".join(i.message for i in issues if i.severity == "error")[:500]
                self._dead_letter(result, tenant, fmt, raw, error=errors or None)
        return result

    # ------------------------------------------------------------------ phase 3 fallbacks
    def _semantic_guarded(
        self,
        index: WatchlistIndex,
        subjects: list[Subject],
        tenant: TenantConfig,
        ai: AiInfo,
        hits: list[RawHit],
        flags: list[ReasonCode],
        extras: _Extras,
    ) -> list[RawHit]:
        """Semantic candidates are additive; if the vector side fails, screening continues on
        the deterministic layer alone (L.3: semantic -> fuzzy only, with a reason code)."""
        breaker = self.breakers.get("semantic", threshold=3, cooldown_s=30.0)
        try:
            if not breaker.allow():
                raise BreakerOpen("semantic")
            FAULTS.check("semantic")
            sem = self.semantic_index(index)
            extra = semantic_hits(
                sem,
                subjects,
                floor=tenant.thresholds.review,
                min_similarity=tenant.semantic.min_similarity,
                top_k=tenant.semantic.top_k,
                acronyms=tenant.semantic.acronyms,
            )
        except Exception as exc:
            if not isinstance(exc, BreakerOpen):
                breaker.failure()
                self.alerts.raise_alert(
                    ops.SEMANTIC_UNAVAILABLE,
                    f"semantic matcher failed ({type(exc).__name__}); fuzzy-only fallback",
                    key="semantic",
                    details={"breaker": breaker.state},
                )
            metrics.FALLBACKS.labels("semantic").inc()
            flags.append(ReasonCode.SEMANTIC_UNAVAILABLE)
            extras.degraded.append("semantic->fuzzy_only")
            return hits
        breaker.success()
        ai.semantic_version = sem.version
        ai.semantic_candidates = len(extra)
        return merge_hits([*hits, *extra])  # additive: can only add or keep hits

    def _shadow_scores(
        self,
        hits: list[RawHit],
        index: WatchlistIndex,
        subjects: list[Subject],
        entity: EntityRequest | None,
        ai: AiInfo,
        flags: list[ReasonCode],
        extras: _Extras,
    ) -> None:
        """Champion (and challenger) shadow scores. Any failure: the deterministic decision
        stands (G.8 / L.4: scorer -> deterministic only), with an ops alert."""
        breaker = self.breakers.get("scorer", threshold=3, cooldown_s=60.0)
        ctx = scoring_context(subjects, entity)
        try:
            if not breaker.allow():
                raise BreakerOpen("scorer")
            FAULTS.check("scorer")
            scorer = self.shadow_scorer_or_default()
            ai.scorer_version = scorer.version
            shadow = list(scorer.score(hits, index.entries, ctx))
            if len(shadow) != len(hits):
                raise ValueError("scorer returned the wrong number of scores")
            extras.shadow = [float(x) for x in shadow]
            breaker.success()
        except Exception as exc:
            log.warning("scorer_unavailable", error_type=type(exc).__name__)
            if not isinstance(exc, BreakerOpen):
                breaker.failure()
                self.alerts.raise_alert(
                    ops.SCORER_UNAVAILABLE,
                    f"precision scorer failed ({type(exc).__name__}); deterministic only",
                    key="scorer",
                    details={"breaker": breaker.state},
                )
            metrics.FALLBACKS.labels("scorer").inc()
            flags.append(ReasonCode.SCORER_UNAVAILABLE)
            extras.degraded.append("scorer->deterministic_only")
            return
        challenger = self.challenger_scorer
        if challenger is None:
            return
        try:  # the challenger is only observed: its failure changes nothing
            scores = list(challenger.score(hits, index.entries, ctx))
            if len(scores) == len(hits):
                extras.challenger = [float(x) for x in scores]
                ai.challenger_version = challenger.version
        except Exception as exc:
            log.warning("challenger_scorer_failed", error_type=type(exc).__name__)

    # ------------------------------------------------------------------ phase 3 DLQ / replay
    def idempotency_key(
        self, tenant: TenantConfig, fmt: str, input_hash: str, versions: dict[str, str]
    ) -> str:
        """Same input + tenant + config + list versions + engine -> same screening (the stored
        result is returned instead of writing a new audit row)."""
        return hashlib.sha256(
            json.dumps(
                [
                    tenant.tenant_id,
                    fmt,
                    input_hash,
                    tenant.config_version,
                    sorted(versions.items()),
                    ENGINE_VERSION,
                ]
            ).encode()
        ).hexdigest()

    def find_idempotent(
        self, fmt: str, raw: bytes, tenant: TenantConfig, versions: dict[str, str]
    ) -> ScreeningResult | None:
        """The stored screening of this exact input against these list versions, if any."""
        if self.db is None:
            return None
        key = self.idempotency_key(tenant, fmt, hashlib.sha256(raw).hexdigest(), versions)
        existing = self.db.find_by_idempotency(tenant.tenant_id, key)
        if existing is None:
            return None
        prior = ScreeningResult.model_validate_json(existing)
        prior.idempotent_replay = True
        return prior

    def _dead_letter(
        self,
        result: ScreeningResult,
        tenant: TenantConfig,
        fmt: str,
        raw: bytes,
        *,
        error: str | None = None,
    ) -> None:
        """Record a message that could not be screened properly (L.9). Never raises: the
        screening result (already fail-closed and persisted) is what the caller gets."""
        if self.db is None or not tenant.dlq.enabled:
            return
        reasons = set(result.reason_codes) & {r.value for r in DLQ_REASONS}
        if not reasons:
            return
        from swift_screening.storage.phase3 import Phase3Store

        stateless = tenant.stateless or tenant.public_mode
        body = None
        if tenant.dlq.store_body and not stateless:
            body = raw.decode("utf-8", "replace")
        reason = sorted(reasons)[0]
        try:
            store = Phase3Store(self.db)
            row = store.dlq_record(
                tenant_id=tenant.tenant_id,
                fmt=fmt,
                input_hash=result.input_hash,
                reason=reason,
                error=error,
                body=body,
                screening_id=result.screening_id,
                now=datetime.now(UTC),
            )
            metrics.DLQ_MESSAGES.labels(tenant.tenant_id, reason).inc()
            if row["attempts"] >= tenant.dlq.alert_after and not row["alerted"]:
                self.alerts.raise_alert(
                    ops.DLQ_POISON_MESSAGE,
                    f"message failed {row['attempts']} times ({row['reason']}); kept in the "
                    f"dead-letter queue as {row['dlq_id']}, replay it after a fix",
                    key=row["dlq_id"],
                    severity="critical",
                    tenant_id=tenant.tenant_id,
                    details={"dlq_id": row["dlq_id"], "input_hash": row["input_hash"]},
                )
                store.dlq_mark_alerted(row["dlq_id"])
        except Exception as exc:  # never let the DLQ break screening
            log.error("dlq_record_failed", error_type=type(exc).__name__)

    def replay_dead_letter(self, tenant: TenantConfig, dlq_id: str) -> dict[str, Any]:
        """Screen a dead-lettered message again (after a parser fix or recovery). It is resolved
        when the new result carries none of the DLQ reasons; its body is then dropped."""
        from swift_screening.storage.phase3 import Phase3Store

        if self.db is None:
            raise LookupError("no database")
        store = Phase3Store(self.db)
        row = store.dlq_get(tenant.tenant_id, dlq_id)
        if row is None:
            raise LookupError("not found")
        if row["body"] is None:
            raise ValueError("no stored body for this message (stateless, purged or resolved)")
        tag = f"replay-{dlq_id}-{row['replays'] + 1}"
        fmt = row["fmt"]
        body: str = row["body"]
        kw: dict[str, Any] = {"replay_tag": tag, "dead_letter": False}
        if fmt == "MT":
            result = self.screen_mt(body, tenant, **kw)
        elif fmt == "MX":
            result = self.screen_mx(body.encode("utf-8"), tenant, **kw)
        elif fmt == "PAIR":
            pair = json.loads(body)
            result = self.screen_pair(pair["mt"], pair["mx"], tenant, **kw)
        elif fmt == "ENTITY":
            result = self.screen_entity(EntityRequest(**json.loads(body)), tenant, **kw)
        else:
            raise ValueError(f"cannot replay format {fmt}")
        failing = set(result.reason_codes) & {r.value for r in DLQ_REASONS}
        outcome = (
            f"still failing: {sorted(failing)}"
            if failing
            else f"{result.decision.value} {result.reason_codes}"
        )
        updated = store.dlq_after_replay(
            dlq_id,
            resolved=not failing,
            screening_id=result.screening_id,
            outcome=outcome,
            now=datetime.now(UTC),
        )
        return {"dlq": updated, "result": result}

    def replay_result(
        self, tenant: TenantConfig, screening_id: str, raw: bytes, fmt: Format
    ) -> dict[str, Any]:
        """L.14 / I.5: re-screen a stored screening's input against the list versions it
        recorded (pinned, not persisted). Works across engine and config versions and reports
        which versions differ."""
        stored = self.get_result(tenant, screening_id)
        if stored is None:
            raise LookupError("not found")
        if hashlib.sha256(raw).hexdigest() != stored.input_hash:
            raise ValueError("the given input does not match the stored input hash")
        pinned = dict(stored.list_versions)
        if fmt == "MT":
            replayed = self.screen_mt(raw.decode("utf-8", "replace"), tenant, list_versions=pinned)
        elif fmt == "MX":
            replayed = self.screen_mx(raw, tenant, list_versions=pinned)
        elif fmt == "PAIR":
            pair = json.loads(raw)
            replayed = self.screen_pair(pair["mt"], pair["mx"], tenant, list_versions=pinned)
        else:
            replayed = self.screen_entity(
                EntityRequest(**json.loads(raw)), tenant, list_versions=pinned
            )
        keys = ("engine_version", "config_version", "rule_set_version", "model_version")
        return {
            "screening_id": screening_id,
            "same_decision": replayed.decision == stored.decision,
            "stored": {"decision": stored.decision.value, **{k: getattr(stored, k) for k in keys}},
            "replayed": {
                "decision": replayed.decision.value,
                **{k: getattr(replayed, k) for k in keys},
            },
            "list_versions": pinned,
            "version_differences": [k for k in keys if getattr(stored, k) != getattr(replayed, k)],
            "result": replayed,
        }

    def _result(
        self,
        tenant: TenantConfig,
        fmt: Format,
        input_hash: str,
        cpm: CanonicalPayment | None,
        issues: list[ParseIssue],
        hits: list[RawHit],
        geo_hits: list[GeoHit],
        versions: dict[str, str],
        entries: list[Any],
        ctx: PolicyContext,
        index: WatchlistIndex | None,
        *,
        t0: float,
        extras: _Extras | None = None,
    ) -> ScreeningResult:
        extras = extras or _Extras()
        engine = self.policy_engine(tenant)
        outcome = engine.evaluate(hits, entries, geo_hits, ctx, tenant)
        stateless = tenant.stateless or tenant.public_mode
        out_hits: list[Hit] = []
        shadow: list[float | None] = (
            list(extras.shadow) if extras.shadow is not None else [None] * len(hits)
        )
        challenger: list[float | None] = (
            list(extras.challenger) if extras.challenger is not None else [None] * len(hits)
        )
        would_suppress = 0
        for h, action, sh, ch in zip(hits, outcome.hit_actions, shadow, challenger, strict=True):
            if action == Decision.PASS:
                continue
            if sh is not None and sh < tenant.scorer.suppress_below:
                would_suppress += 1
            e = entries[h.entry_idx]
            out_hits.append(
                Hit(
                    hit_id=f"hit_{len(out_hits) + 1}",
                    field=h.subject.path,
                    role=h.subject.role,
                    input_value=None if stateless else h.matched_input,
                    matched_entry=MatchedEntry(
                        list=e.list_id,
                        id=e.entry_id,
                        name=e.name,
                        matched_name=h.name.raw if h.name else (h.identifier or e.name),
                        matched_name_kind=h.name.kind if h.name else "identifier",
                        list_type=e.list_type.value,
                        entry_type=e.entry_type,
                        programs=e.programs,
                    ),
                    match_type=sorted(h.methods),
                    candidate_sources=sorted(h.sources),
                    score=None if tenant.public_mode else round(h.score, 4),
                    action=action.value,
                    explanation=explain_hit(h, e, action, stateless=stateless),
                    shadow_score=None if sh is None or tenant.public_mode else sh,
                    challenger_score=None if ch is None or tenant.public_mode else ch,
                )
            )
        if extras.ai is not None:
            extras.ai.shadow_would_suppress = would_suppress
        findings = [
            GeoFinding(
                rule_id=g.rule_id,
                kind=g.kind,
                field=g.path,
                input_value=None if stateless else g.input_value,
                matched=g.matched,
                method=g.method,
                action=a.value,
                explanation=explain_geo(g, stateless=stateless),
            )
            for g, a in zip(geo_hits, outcome.geo_actions, strict=True)
        ]
        scores = [
            h.score for h, a in zip(hits, outcome.hit_actions, strict=True) if a != Decision.PASS
        ]
        risk = max([*scores, *([1.0] if findings else [])], default=0.0)
        result = ScreeningResult(
            screening_id=f"scr_{uuid.uuid4().hex[:24]}",
            tenant_id=tenant.tenant_id,
            decision=outcome.decision,
            reason_codes=[r.value for r in outcome.reasons],
            risk_score=None if tenant.public_mode else round(risk, 4),
            message_type=extras.message_type
            or (cpm.message_type if cpm else (None if fmt != "ENTITY" else "ENTITY")),
            message_id=None if stateless or cpm is None else cpm.message_id,
            uetr=cpm.uetr if cpm else None,
            input_hash=input_hash,
            hits=out_hits,
            geo_findings=findings,
            parse_issues=issues,
            list_versions=versions,
            stale_lists=ctx.stale_lists,
            rule_set_version=getattr(engine, "version", RULE_SET_VERSION),
            config_version=tenant.config_version,
            cpm_version=CPM_VERSION if cpm else None,
            engine_version=ENGINE_VERSION,
            stateless=stateless,
            summary=_summary(outcome.decision, out_hits, findings),
            created_at=datetime.now(UTC),
            ai=extras.ai,
            truncation_findings=extras.truncations,
            corridor=extras.corridor,
            degraded=extras.degraded,
        )
        result.latency_ms = round((time.perf_counter() - t0) * 1000, 2)
        metrics.SCREENINGS.labels(tenant.tenant_id, result.decision.value, fmt).inc()
        metrics.LATENCY.labels(fmt).observe(result.latency_ms / 1000)
        for r in result.reason_codes:
            metrics.REASONS.labels(r).inc()
        log.info(
            "screened",
            screening_id=result.screening_id,
            tenant=tenant.tenant_id,
            decision=result.decision.value,
            reasons=result.reason_codes,
            hits=len(out_hits),
            latency_ms=result.latency_ms,
        )
        return result

    def policy_engine(self, tenant: TenantConfig) -> Any:
        """The tenant's PolicyEngine: Python by default; OPA when configured. A configured engine
        that is not available fails closed (every message held for review)."""
        engine = self.policy_engines.get(tenant.policy.engine)
        if engine is not None:
            return engine
        from swift_screening.adapters import PythonPolicyEngine

        python = self.policy_engines.setdefault("python", PythonPolicyEngine())
        if tenant.policy.engine == "python":
            return python
        from swift_screening.decision.opa import UnavailablePolicyEngine

        return UnavailablePolicyEngine(python, tenant.policy.engine)

    def _persist(self, result: ScreeningResult, tenant: TenantConfig, idem_key: str) -> None:
        if self.db is None:
            return
        data = result.model_dump(mode="json")
        stateless = tenant.stateless or tenant.public_mode
        if stateless:
            data = redact_result(data)
        audit = {
            "screening_id": result.screening_id,
            "input_hash": result.input_hash,
            "decision": result.decision.value,
            "reason_codes": result.reason_codes,
            "list_versions": result.list_versions,
            "config_version": result.config_version,
            "rule_set_version": result.rule_set_version,
            "model_version": result.model_version,
            "engine_version": result.engine_version,
            "hits": [
                f"{h.matched_entry.list}:{h.matched_entry.id}:{h.action}" for h in result.hits
            ],
            "geo": [f"{g.rule_id}:{g.action}" for g in result.geo_findings],
        }
        alert = None
        if tenant.cases.enabled and result.decision != Decision.PASS:  # J.1
            scores = [h.score for h in result.hits if h.score is not None]
            alert = {
                "alert_id": f"alr_{uuid.uuid4().hex[:24]}",
                "tenant_id": tenant.tenant_id,
                "screening_id": result.screening_id,
                "decision": result.decision.value,
                "max_score": max(scores) if scores else None,
                "hit_count": len(result.hits),
                "status": "open",
                "created_at": result.created_at,
                "updated_at": result.created_at,
                "sla_due_at": result.created_at + timedelta(hours=tenant.cases.sla_hours),
            }
        saved = self.db.save_result_with_audit(
            screening_id=result.screening_id,
            tenant_id=tenant.tenant_id,
            idempotency_key=idem_key,
            input_hash=result.input_hash,
            decision=result.decision.value,
            result_json=json.dumps(data),
            redacted=stateless,
            audit_payload=audit,
            created_at=result.created_at,
            alert=alert,
        )
        if not saved:  # concurrent duplicate submission: return the stored one
            existing = self.db.find_by_idempotency(tenant.tenant_id, idem_key)
            if existing:
                stored = ScreeningResult.model_validate_json(existing)
                result.screening_id = stored.screening_id
                result.idempotent_replay = True

    def get_result(self, tenant: TenantConfig, screening_id: str) -> ScreeningResult | None:
        if self.db is None:
            return None
        raw = self.db.get_result(tenant.tenant_id, screening_id)
        return ScreeningResult.model_validate_json(raw) if raw else None


# ---------------------------------------------------------------------- helpers
def entity_subjects(req: EntityRequest) -> list[Subject]:
    party = Party(
        role=PartyRole.MENTIONED,
        name=req.name,
        name_lines=[req.name],
        country=req.country,
        party_type=req.entity_type
        if req.entity_type in {"individual", "organisation"}
        else "unknown",
        provenance=[Provenance(source_format="MX", message_type="entity", path="ENTITY:name")],
    )
    for ident in req.identifiers or []:
        try:
            id_type = IdentifierType(ident.get("type", "OTHER").upper())
        except ValueError:
            id_type = IdentifierType.OTHER
        party.identifiers.append(Identifier(type=id_type, value=ident.get("value", "")))
    cpm = CanonicalPayment(source_format="MX", message_type="entity", raw_hash="", parties=[party])
    return extract_subjects(cpm)


def _parse_pair(
    raw: bytes,
) -> tuple[CanonicalPayment | None, list[CanonicalPayment], list[Subject], list[ParseIssue]]:
    """Parse both sides of an MT/MX pair. A side that fails is screened line by line
    (degraded) and reported as PARSE_FAILED; the other side is still screened normally."""
    pair = json.loads(raw)
    cpms: list[CanonicalPayment] = []
    subjects: list[Subject] = []
    issues: list[ParseIssue] = []
    for side in ("mt", "mx"):
        text = str(pair.get(side) or "")
        try:
            c = parse_mt(text) if side == "mt" else parse_mx(text.encode("utf-8"))
        except ParseError as exc:
            issues.append(
                ParseIssue(
                    code="PARSE_FAILED",
                    message=f"{side.upper()}: {exc}",
                    path=exc.path,
                    severity="error",
                )
            )
            subjects += _degraded_subjects(text.encode("utf-8"))
            continue
        cpms.append(c)
        subjects += extract_subjects(c)
        issues += [
            ParseIssue(code=w.code, message=w.message, path=w.path, severity=w.severity)
            for w in c.parse_warnings
        ]
    primary = cpms[-1] if cpms else None  # MX (untruncated) when available
    return primary, cpms, subjects, issues


_DEBTOR_ROLES = (
    PartyRole.ORDERING_CUSTOMER,
    PartyRole.ULTIMATE_DEBTOR,
    PartyRole.ORDERING_INSTITUTION,
    PartyRole.SENDER,
)
_CREDITOR_ROLES = (
    PartyRole.BENEFICIARY,
    PartyRole.ULTIMATE_CREDITOR,
    PartyRole.ACCOUNT_WITH_INSTITUTION,
    PartyRole.RECEIVER,
)


def _party_country(p: Party) -> str | None:
    if p.country and len(p.country) == 2 and p.country.isalpha():
        return p.country.upper()
    for ident in p.identifiers:
        v = (ident.value or "").replace(" ", "").upper()
        if ident.type == IdentifierType.BIC and len(v) in {8, 11} and v[4:6].isalpha():
            return v[4:6]
    return None


def corridor_of(cpms: list[CanonicalPayment]) -> str | None:
    """``<debtor country>-><creditor country>`` (first role with a known country on each side,
    ``??`` when a side is unknown). Country codes only, never names: safe in stateless mode."""
    if not cpms:
        return None

    def side(roles: tuple[PartyRole, ...]) -> str:
        for role in roles:
            for c in cpms:
                for party in c.parties:
                    if party.role == role and (cc := _party_country(party)):
                        return cc
        return "??"

    src, dst = side(_DEBTOR_ROLES), side(_CREDITOR_ROLES)
    return None if src == dst == "??" else f"{src}->{dst}"


def _worst_status(statuses: list[str]) -> str:
    for s in ("malformed", "unavailable", "external_not_allowed", "ok", "no_text"):
        if s in statuses:
            return s
    return "disabled"


def scoring_context(subjects: list[Subject], entity: EntityRequest | None) -> ScoringContext:
    ctx = ScoringContext(dob=entity.date_of_birth if entity else None)
    for s in subjects:
        if s.kind == "country":
            key = s.path.split("/line")[0].split("#")[0].split("/address")[0]
            ctx.countries_by_field.setdefault(key, set()).add(s.value.upper())
    return ctx


def _degraded_subjects(raw: bytes) -> list[Subject]:
    """Parse failed: still screen every line of the raw input (fail closed, but informed)."""
    text = raw.decode("utf-8", "replace")
    out: list[Subject] = []
    for i, line in enumerate(text.splitlines()[:2000]):
        line = line.strip()
        if not line:
            continue
        if line.startswith(":") and line.count(":") >= 2:
            line = line.split(":", 2)[2]
        line = line.replace("<", " <").strip()
        out.append(Subject("text", line, f"RAW:line{i}", origin="free_text"))
        if len(line) <= 140:
            out.append(Subject("name", line, f"RAW:line{i}", origin="free_text_rule"))
    return out


def _geo(geo: GeoRules, subjects: list[Subject]) -> list[GeoHit]:
    found: dict[tuple[str, str], GeoHit] = {}
    for s in subjects:
        hits: list[GeoHit] = []
        if s.kind == "country":
            if (h := geo.check_code(s.value, s.path)) is not None:
                hits.append(h)
        elif s.kind == "text":
            hits.extend(geo.check_text(s.value, s.path))
        for h in hits:
            found.setdefault((h.rule_id, h.path.split("#")[0].split("/line")[0]), h)
    return list(found.values())


def _summary(decision: Decision, hits: list[Hit], geo: list[GeoFinding]) -> str:
    if decision == Decision.PASS:
        return "No match at or above the review threshold."
    parts = []
    if hits:
        lists = sorted({h.matched_entry.list for h in hits})
        parts.append(f"{len(hits)} watchlist hit(s) on {', '.join(lists)}")
    if geo:
        parts.append(f"{len(geo)} embargo/region finding(s)")
    return "; ".join(parts) or "Held for review (fail closed)."
