"""Phase 2 API routes: MT/MX pair screening, batch + jobs, LLM explanations, case management,
feedback, AI status and the minimal case UI.

Kept in its own module so the Phase 1 routes in ``app.py`` stay unchanged. No
``from __future__ import annotations`` here: FastAPI resolves the dependency annotations at
definition time from this function's closure.
"""

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any, Literal, Protocol

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from swift_screening.batch import BatchError, BatchItem, BatchProcessor
from swift_screening.cases import CaseError, CaseService
from swift_screening.config.models import AppConfig, TenantConfig
from swift_screening.decision.llm_explain import explain
from swift_screening.decision.models import ScreeningResult
from swift_screening.llm.prompts import CURRENT as PROMPT_VERSIONS
from swift_screening.service import ScreeningService

UI_HTML = Path(__file__).with_name("ui.html")


class _Who(Protocol):
    """The authenticated caller (``app.Caller``): only the tenant is used here."""

    tenant: TenantConfig


# ----------------------------------------------------------------------------- request models
class PairBody(BaseModel):
    mt: str = Field(min_length=1, description="Raw SWIFT MT message")
    mx: str = Field(min_length=1, description="ISO 20022 XML of the same payment")


class BatchItemBody(BaseModel):
    format: str = Field(description="MT | MX | ENTITY", max_length=16)
    message: str | None = Field(None, description="Raw MT text or MX XML (MT/MX items)")
    entity: dict[str, Any] | None = Field(None, description="Entity request (ENTITY items)")
    ref: str | None = Field(None, max_length=128, description="Caller reference, echoed back")


class BatchBody(BaseModel):
    items: list[BatchItemBody] = Field(min_length=1, max_length=100_000)
    webhook_url: str | None = Field(None, max_length=2048)


class DispositionBody(BaseModel):
    disposition: Literal["true_match", "false_positive", "needs_info"]
    reason: str = Field(min_length=3, max_length=4000)
    analyst_id: str = Field(min_length=1, max_length=128)


class ApprovalBody(BaseModel):
    approve: bool
    reason: str = Field(min_length=3, max_length=4000)
    analyst_id: str = Field(min_length=1, max_length=128)


class FeedbackBody(BaseModel):
    label: Literal["true_match", "false_positive"]
    reason: str = Field(min_length=3, max_length=4000)
    analyst_id: str = Field(min_length=1, max_length=128)
    hit_ids: list[str] | None = Field(None, max_length=500)


# ----------------------------------------------------------------------------- response models
class JobAccepted(BaseModel):
    job_id: str
    state: str
    total: int
    status_url: str


class JobItem(BaseModel):
    item_index: int
    ref: str | None = None
    screening_id: str | None = None
    decision: str
    reason_codes: list[str]
    error: str | None = None


class JobStatus(BaseModel):
    job_id: str
    state: str
    total: int
    processed: int
    counts: dict[str, int]
    webhook_url: str | None = None
    webhook_state: str | None = None
    webhook_attempts: int = 0
    webhook_last_error: str | None = None
    error: str | None = None
    created_at: str
    finished_at: str | None = None
    items: list[JobItem]


class ExplanationOut(BaseModel):
    screening_id: str
    explanation: str
    source: Literal["llm", "template"]
    prompt_version: str | None = None
    llm_provider: str | None = None
    rejected_reason: str | None = None


class AlertOut(BaseModel):
    alert_id: str
    screening_id: str
    decision: str
    status: str
    max_score: float | None = None
    hit_count: int
    created_at: str
    updated_at: str
    sla_due_at: str
    sla_breached: bool
    four_eyes_required: bool
    disposition: str | None = None
    reason: str | None = None
    analyst_id: str | None = None
    approver_id: str | None = None
    approver_reason: str | None = None
    closed_at: str | None = None


class AlertEvidence(BaseModel):
    hit_id: str
    field: str
    role: str | None = None
    input_value: str | None = None
    input_highlights: list[list[int]]
    list: str
    entry_id: str
    entry_name: str
    matched_name: str
    score: float | None = None
    shadow_score: float | None = None
    action: str
    explanation: str


class AlertDetail(AlertOut):
    result: ScreeningResult | None = None
    evidence: list[AlertEvidence]


class FeedbackOut(BaseModel):
    feedback_id: str
    screening_id: str
    hit_id: str
    label: str
    reason: str
    analyst_id: str
    source: str
    created_at: str
    pair: dict[str, Any]


class AiStatus(BaseModel):
    llm_provider: str
    llm_configured: bool
    llm_external: bool
    llm_circuit: str
    prompt_versions: dict[str, str]
    tenant: dict[str, Any]
    scorer_version: str | None = None
    semantic_version: str | None = None


def _inline_schema(model: type[BaseModel]) -> dict[str, Any]:
    """JSON schema with nested ``$defs`` inlined (``openapi_extra`` bodies cannot use them)."""
    schema = model.model_json_schema()
    defs = schema.pop("$defs", {})

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                return walk(defs[ref.split("/")[-1]])
            return {k: walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    out: dict[str, Any] = walk(schema)
    return out


def register_phase2(
    app: FastAPI,
    service: ScreeningService,
    config: AppConfig,
    *,
    caller: Callable[..., Any],
    read_body: Callable[..., Awaitable[bytes]],
    run_screen: Callable[..., Awaitable[ScreeningResult]],
    errors: Callable[..., dict[int | str, dict[str, Any]]],
    batch_workers: int = 2,
) -> None:
    batch = BatchProcessor(service, workers=batch_workers) if service.db is not None else None
    cases = CaseService(service.db, service.get_result) if service.db is not None else None
    app.state.batch = batch
    app.state.cases = cases

    def need_cases() -> CaseService:
        if cases is None:
            raise HTTPException(503, "case management needs a database")
        return cases

    def need_batch() -> BatchProcessor:
        if batch is None:
            raise HTTPException(503, "batch screening needs a database")
        return batch

    def case_call(fn: Callable[[], Any]) -> Awaitable[Any]:
        async def run() -> Any:
            try:
                return await run_in_threadpool(fn)
            except CaseError as exc:
                raise HTTPException(exc.status, exc.detail) from exc

        return run()

    async def json_body(request: Request, tenant: TenantConfig, model: type[Any]) -> Any:
        body = await read_body(request, tenant, {"application/json"})
        try:
            return model.model_validate_json(body)
        except Exception as exc:
            raise HTTPException(422, f"invalid request: {exc}") from exc

    def body_doc(model: type[BaseModel]) -> dict[str, Any]:
        return {
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": _inline_schema(model)}},
            }
        }

    # ------------------------------------------------------------------ screening
    @app.post(
        "/v1/screen/pair",
        response_model=ScreeningResult,
        tags=["screening"],
        summary="MT<->MX translation check",
        description=(
            "Screens the MT and the MX form of one payment together. MT fields that are a "
            "truncated form of the MX value are reported in `truncation_findings` with reason "
            "code TRUNCATION_DETECTED; the untruncated MX value is always screened."
        ),
        responses=errors(401, 413, 415, 422, 429, 503),
        openapi_extra=body_doc(PairBody),
    )
    async def screen_pair(
        request: Request, who: Annotated[_Who, Depends(caller)]
    ) -> ScreeningResult:
        parsed: PairBody = await json_body(request, who.tenant, PairBody)
        body = parsed.model_dump_json().encode()
        return await run_screen(
            "PAIR", body, who.tenant, lambda: service.screen_pair(parsed.mt, parsed.mx, who.tenant)
        )

    @app.post(
        "/v1/screen/batch",
        status_code=202,
        response_model=JobAccepted,
        tags=["batch"],
        summary="Submit a batch for asynchronous screening",
        description=(
            "Returns a job ID at once. Every item is screened like a single request (its own "
            "result, audit row and alert). Invalid items get REVIEW / PARSE_FAILED; the rest "
            "are processed. If `webhook_url` is given (host must be on the tenant allow-list) "
            "a signed `batch.completed` event is POSTed with retries and backoff."
        ),
        responses=errors(401, 413, 415, 422, 429, 503),
        openapi_extra=body_doc(BatchBody),
    )
    async def screen_batch(request: Request, who: Annotated[_Who, Depends(caller)]) -> JobAccepted:
        proc = need_batch()
        raw = await read_body(
            request, who.tenant, {"application/json"}, who.tenant.batch.max_body_bytes
        )
        try:
            parsed = BatchBody.model_validate_json(raw)
        except Exception as exc:
            raise HTTPException(422, f"invalid request: {exc}") from exc
        items = [BatchItem(i.format, i.message, i.entity, i.ref) for i in parsed.items]
        try:
            job_id = await run_in_threadpool(proc.submit, who.tenant, items, parsed.webhook_url)
        except BatchError as exc:
            raise HTTPException(exc.status, exc.detail) from exc
        return JobAccepted(
            job_id=job_id, state="queued", total=len(items), status_url=f"/v1/jobs/{job_id}"
        )

    @app.get(
        "/v1/jobs/{job_id}",
        response_model=JobStatus,
        tags=["batch"],
        responses=errors(401, 404, 422, 429, 503),
    )
    async def job_status(
        job_id: str,
        who: Annotated[_Who, Depends(caller)],
        limit: Annotated[int, Query(ge=1, le=10_000)] = 1000,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> JobStatus:
        proc = need_batch()
        job = await run_in_threadpool(proc.status, who.tenant, job_id, limit=limit, offset=offset)
        if job is None:
            raise HTTPException(404, "not found")
        return JobStatus.model_validate(job)

    # ------------------------------------------------------------------ explanations
    @app.post(
        "/v1/results/{screening_id}/explain",
        response_model=ExplanationOut,
        tags=["ai"],
        summary="Readable explanation of a result (LLM with evidence guard, template fallback)",
        responses=errors(401, 404, 422, 429, 503),
    )
    async def explain_result(
        screening_id: str, who: Annotated[_Who, Depends(caller)]
    ) -> ExplanationOut:
        result = await run_in_threadpool(service.get_result, who.tenant, screening_id)
        if result is None:
            raise HTTPException(404, "not found")
        out = await run_in_threadpool(explain, result, who.tenant, service.llm)
        if service.db is not None:
            await run_in_threadpool(
                service.db.append_audit,
                who.tenant.tenant_id,
                "explanation",
                screening_id,
                {
                    "source": out.source,
                    "prompt_version": out.prompt_version,
                    "llm_provider": out.llm_provider,
                    "rejected_reason": out.rejected_reason,
                },
            )
        return ExplanationOut(screening_id=screening_id, **out.as_dict())

    @app.get("/v1/ai/status", response_model=AiStatus, tags=["ai"], responses=errors(401, 422, 429))
    async def ai_status(who: Annotated[_Who, Depends(caller)]) -> AiStatus:
        t = who.tenant
        scorer_version = None
        if t.scorer.mode != "off":
            try:
                scorer_version = service.shadow_scorer_or_default().version
            except Exception:
                scorer_version = None
        return AiStatus(
            llm_provider=service.llm.name,
            llm_configured=service.llm.configured,
            llm_external=service.llm.external,
            llm_circuit=service.llm.breaker.state,
            prompt_versions={k: f"{k}.{v}" for k, v in PROMPT_VERSIONS.items()},
            tenant={
                "llm": t.llm.model_dump(),
                "semantic": t.semantic.model_dump(),
                "scorer": t.scorer.model_dump(),
                "cases": t.cases.model_dump(),
                "translation": t.translation.model_dump(),
                "batch": {
                    "max_items": t.batch.max_items,
                    "webhooks_enabled": bool(
                        t.batch.webhook_secret and t.batch.webhook_allowed_hosts
                    ),
                },
            },
            scorer_version=scorer_version,
            semantic_version="concept-sparse-v1" if t.semantic.enabled else None,
        )

    # ------------------------------------------------------------------ cases
    @app.get(
        "/v1/alerts",
        response_model=list[AlertOut],
        tags=["cases"],
        responses=errors(401, 422, 429, 503),
    )
    async def list_alerts(
        who: Annotated[_Who, Depends(caller)],
        status: Annotated[
            str | None,
            Query(
                description="open | needs_info | pending_approval | closed_true_match | "
                "closed_false_positive | active | all",
                max_length=32,
            ),
        ] = None,
        decision: Annotated[Literal["REVIEW", "BLOCK"] | None, Query()] = None,
        sla_breached: Annotated[bool | None, Query()] = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> list[dict[str, Any]]:
        cs = need_cases()
        out: list[dict[str, Any]] = await case_call(
            lambda: cs.list_alerts(
                who.tenant,
                status=status,
                decision=decision,
                sla_breached=sla_breached,
                limit=limit,
                offset=offset,
            )
        )
        return out

    @app.get(
        "/v1/alerts/{alert_id}",
        response_model=AlertDetail,
        tags=["cases"],
        responses=errors(401, 404, 422, 429, 503),
    )
    async def get_alert(alert_id: str, who: Annotated[_Who, Depends(caller)]) -> dict[str, Any]:
        cs = need_cases()
        out: dict[str, Any] = await case_call(lambda: cs.get_alert(who.tenant, alert_id))
        return out

    @app.post(
        "/v1/alerts/{alert_id}/disposition",
        response_model=AlertOut,
        tags=["cases"],
        summary="Record an analyst disposition (reason mandatory)",
        description=(
            "true_match closes the alert. false_positive on a BLOCK or on a hit scoring at or "
            "above the four-eyes threshold moves it to pending_approval; otherwise it closes. "
            "needs_info keeps it open. 409 if the alert is not open."
        ),
        responses=errors(401, 404, 409, 415, 422, 429, 503),
        openapi_extra=body_doc(DispositionBody),
    )
    async def dispose(
        alert_id: str, request: Request, who: Annotated[_Who, Depends(caller)]
    ) -> dict[str, Any]:
        cs = need_cases()
        b: DispositionBody = await json_body(request, who.tenant, DispositionBody)
        out: dict[str, Any] = await case_call(
            lambda: cs.dispose(
                who.tenant,
                alert_id,
                disposition=b.disposition,
                reason=b.reason,
                analyst_id=b.analyst_id,
            )
        )
        return out

    @app.post(
        "/v1/alerts/{alert_id}/approval",
        response_model=AlertOut,
        tags=["cases"],
        summary="Four-eyes approval of a pending false-positive / BLOCK release",
        description="The approver must differ from the analyst who made the disposition (409).",
        responses=errors(401, 404, 409, 415, 422, 429, 503),
        openapi_extra=body_doc(ApprovalBody),
    )
    async def approve(
        alert_id: str, request: Request, who: Annotated[_Who, Depends(caller)]
    ) -> dict[str, Any]:
        cs = need_cases()
        b: ApprovalBody = await json_body(request, who.tenant, ApprovalBody)
        out: dict[str, Any] = await case_call(
            lambda: cs.approve(
                who.tenant, alert_id, approve=b.approve, reason=b.reason, analyst_id=b.analyst_id
            )
        )
        return out

    # ------------------------------------------------------------------ feedback
    @app.post(
        "/v1/feedback/{screening_id}",
        response_model=list[FeedbackOut],
        status_code=201,
        tags=["cases"],
        summary="Label the hits of a result (stored as training pairs)",
        responses=errors(401, 404, 415, 422, 429, 503),
        openapi_extra=body_doc(FeedbackBody),
    )
    async def feedback(
        screening_id: str, request: Request, who: Annotated[_Who, Depends(caller)]
    ) -> list[dict[str, Any]]:
        cs = need_cases()
        b: FeedbackBody = await json_body(request, who.tenant, FeedbackBody)
        out: list[dict[str, Any]] = await case_call(
            lambda: cs.feedback(
                who.tenant,
                screening_id,
                label=b.label,
                reason=b.reason,
                analyst_id=b.analyst_id,
                hit_ids=b.hit_ids,
            )
        )
        return out

    @app.get(
        "/v1/feedback",
        response_model=list[FeedbackOut],
        tags=["cases"],
        responses=errors(401, 422, 429, 503),
    )
    async def list_feedback(
        who: Annotated[_Who, Depends(caller)], limit: Annotated[int, Query(ge=1, le=1000)] = 100
    ) -> list[dict[str, Any]]:
        cs = need_cases()
        out: list[dict[str, Any]] = await case_call(
            lambda: cs.list_feedback(who.tenant, limit=limit)
        )
        return out

    # ------------------------------------------------------------------ UI
    @app.get("/ui", response_class=HTMLResponse, include_in_schema=False)
    async def ui() -> HTMLResponse:
        return HTMLResponse(UI_HTML.read_text(encoding="utf-8"))
