"""Phase 3 API routes: operational status, ops alerts, drift, dead-letter queue + replay,
result replay, governance proposals (rule mining, parser agent, review, apply), model registry
and signed config versions / approvals.

Kept in its own module so the Phase 1/2 routes stay unchanged. Every route authenticates with the
tenant API key and only ever shows that tenant's data (dependency health is global but carries
no tenant data). Reviewer / approver ids are supplied by the caller, as with Phase 2 analyst ids;
bind them to SSO identities in production (see docs/adr/0004).
"""

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any, Literal, Protocol

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from swift_screening.api.phase2 import _inline_schema
from swift_screening.config.models import AppConfig, TenantConfig
from swift_screening.config.versioning import ApprovalError, ConfigManager
from swift_screening.decision.models import ScreeningResult
from swift_screening.evolution.governance import Governance, GovernanceError, benchmark_effect
from swift_screening.evolution.registry import ModelRegistry, RegistryError
from swift_screening.health.faults import FAULTS
from swift_screening.service import ScreeningService


class _Who(Protocol):
    tenant: TenantConfig


# ----------------------------------------------------------------------------- models
class ReviewBody(BaseModel):
    reviewer_id: str = Field(min_length=1, max_length=128)
    approve: bool
    reason: str = Field(min_length=3, max_length=4000)


class ApplyBody(BaseModel):
    applied_by: str = Field(min_length=1, max_length=128)


class ConfigApprovalBody(BaseModel):
    config_version: str = Field(min_length=4, max_length=64)
    approver_id: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=3, max_length=4000)


class OpsStatus(BaseModel):
    status: Literal["ok", "degraded", "critical"]
    dependencies: dict[str, Any]
    breakers: list[dict[str, Any]]
    lists: list[dict[str, Any]]
    models: dict[str, Any]
    config: dict[str, Any]
    dlq_open: int | None = None
    faults_active: list[str] = Field(default_factory=list)


class Proposal(BaseModel):
    proposal_id: str
    tenant_id: str
    kind: str
    source: str
    title: str
    status: str
    sensitivity: str
    labels: list[str]
    patch: dict[str, Any]
    diff_text: str
    evidence: dict[str, Any]
    effect: dict[str, Any]
    approvals: list[dict[str, Any]]
    created_by: str
    created_at: str
    updated_at: str
    applied_config_version: str | None = None


class ApplyResult(BaseModel):
    proposal: Proposal
    config_version: str
    patched_config: str | None = None
    next_step: str


class DlqEntry(BaseModel):
    dlq_id: str
    tenant_id: str
    fmt: str
    input_hash: str
    reason: str
    error: str | None = None
    attempts: int
    status: str
    alerted: bool
    has_body: bool
    replays: int
    last_screening_id: str | None = None
    first_at: str
    last_at: str
    resolved_at: str | None = None
    resolution: str | None = None


class DlqReplayOut(BaseModel):
    dlq: DlqEntry
    result: ScreeningResult


class ReplayOut(BaseModel):
    screening_id: str
    same_decision: bool
    stored: dict[str, Any]
    replayed: dict[str, Any]
    list_versions: dict[str, str]
    version_differences: list[str]
    result: ScreeningResult


def _body(model: type[BaseModel]) -> dict[str, Any]:
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": _inline_schema(model)}},
        }
    }


REPLAY_BODY = {
    "requestBody": {
        "required": True,
        "content": {
            "text/plain": {"schema": {"type": "string", "description": "Original MT message"}},
            "application/xml": {"schema": {"type": "string", "description": "Original MX XML"}},
            "application/json": {
                "schema": {"type": "object", "description": "Original entity / pair JSON"}
            },
        },
    }
}

REPLAY_TYPES = {
    "MT": {"text/plain", "application/x-swift-mt", "application/octet-stream"},
    "MX": {"application/xml", "text/xml"},
    "ENTITY": {"application/json"},
    "PAIR": {"application/json"},
}


def register_phase3(
    app: FastAPI,
    service: ScreeningService,
    config_holder: dict[str, AppConfig],
    *,
    caller: Callable[..., Any],
    read_body: Callable[..., Awaitable[bytes]],
    errors: Callable[..., dict[int | str, dict[str, Any]]],
    config_manager: ConfigManager | None = None,
    registry: ModelRegistry | None = None,
    config_path: Path | None = None,
) -> None:
    Who = Annotated[_Who, Depends(caller)]
    if config_manager is None:  # apps built without one still record versions / approvals
        config_manager = ConfigManager(
            None, config_holder["config"], db=service.db, alerts=service.alerts
        )

    def need_db() -> None:
        if service.db is None:
            raise HTTPException(503, "this feature needs a database")

    def governance() -> Governance:
        need_db()
        return Governance(
            service.db,
            lambda: config_holder["config"],
            effect=benchmark_effect(service),
            config_path=config_path,
        )

    async def call(fn: Callable[[], Any]) -> Any:
        try:
            return await run_in_threadpool(fn)
        except (GovernanceError, RegistryError, ApprovalError) as exc:
            raise HTTPException(exc.status, exc.detail) from exc
        except LookupError as exc:
            raise HTTPException(404, "not found") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    # ------------------------------------------------------------------ ops
    @app.get(
        "/v1/ops/status",
        response_model=OpsStatus,
        tags=["ops"],
        summary="Dependency health, circuit breakers, list freshness, models, config",
        responses=errors(401, 422, 429),
    )
    async def ops_status(who: Who) -> OpsStatus:
        def build() -> OpsStatus:
            t = who.tenant
            db_ok = service.db.ping() if service.db is not None else None
            lists = [
                service.store.status(lid, t.lists.sla_for(lid)).model_dump(mode="json")
                for lid in t.lists.enabled
            ]
            breakers = [b.snapshot() for b in service.breakers.all()]
            breakers.append({**service.llm.breaker.snapshot(), "name": "llm"})
            for name, eng in service.policy_engines.items():
                if hasattr(eng, "breaker"):
                    breakers.append({**eng.breaker.snapshot(), "name": f"policy:{name}"})
            deps: dict[str, Any] = {
                "database": "ok" if db_ok else ("down" if db_ok is False else "not_configured"),
                "lists": "ok"
                if lists and not any(x["stale"] for x in lists)
                else ("stale" if lists else "none_loaded"),
                "llm": service.llm.breaker.state if service.llm.configured else "not_configured",
                "policy_engine": t.policy.engine,
            }
            for b in breakers:
                deps.setdefault(str(b["name"]), b["state"])
            models: dict[str, Any] = {}
            if registry is not None:
                for kind in ("scorer", "prompt"):
                    st = registry.state(kind)
                    models[kind] = {"champion": st["champion"], "challenger": st["challenger"]}
            dlq_open = None
            if service.db is not None:
                from swift_screening.storage.phase3 import Phase3Store

                dlq_open = len(Phase3Store(service.db).dlq_open_ids(t.tenant_id))
            critical = (
                db_ok is False
                or any(b["state"] == "open" for b in breakers)
                or (lists and any(x["stale"] for x in lists) and t.lists.stale_action == "hold")
            )
            degraded = any(b["state"] != "closed" for b in breakers) or any(
                x["stale"] or x.get("pending_version") for x in lists
            )
            return OpsStatus(
                status="critical" if critical else ("degraded" if degraded else "ok"),
                dependencies=deps,
                breakers=breakers,
                lists=lists,
                models=models,
                config={
                    "config_version": t.config_version,
                    "last_reload": config_manager.last_reload if config_manager else None,
                },
                dlq_open=dlq_open,
                faults_active=FAULTS.active(),
            )

        out: OpsStatus = await run_in_threadpool(build)
        return out

    @app.get(
        "/v1/ops/alerts",
        response_model=list[dict[str, Any]],
        tags=["ops"],
        responses=errors(401, 422, 429),
    )
    async def ops_alerts(
        who: Who,
        kind: Annotated[str | None, Query(max_length=64)] = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = await run_in_threadpool(
            service.alerts.recent, tenant_id=who.tenant.tenant_id, kind=kind, limit=limit
        )
        return out

    @app.get(
        "/v1/ops/drift",
        response_model=dict[str, Any],
        tags=["ops"],
        summary="Drift per corridor and message type (current vs baseline window)",
        responses=errors(401, 422, 429, 503),
    )
    async def ops_drift(
        who: Who,
        window_hours: Annotated[float, Query(gt=0, le=24 * 90)] = 24.0,
        baseline_hours: Annotated[float, Query(gt=0, le=24 * 365)] = 24.0 * 7,
        raise_alerts: Annotated[bool, Query()] = False,
    ) -> dict[str, Any]:
        from swift_screening.evolution.drift import drift_report

        need_db()
        out: dict[str, Any] = await run_in_threadpool(
            lambda: drift_report(
                service.db,  # type: ignore[arg-type]
                who.tenant,
                window_hours=window_hours,
                baseline_hours=baseline_hours,
                alerts=service.alerts if raise_alerts else None,
            )
        )
        return out

    # ------------------------------------------------------------------ DLQ
    @app.get(
        "/v1/dlq",
        response_model=list[DlqEntry],
        tags=["ops"],
        summary="Dead-letter queue: messages that could not be screened properly",
        responses=errors(401, 422, 429, 503),
    )
    async def dlq_list(
        who: Who,
        status: Annotated[Literal["open", "resolved", "discarded", "all"], Query()] = "open",
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> list[dict[str, Any]]:
        from swift_screening.storage.phase3 import Phase3Store

        need_db()
        out: list[dict[str, Any]] = await run_in_threadpool(
            Phase3Store(service.db).dlq_list,  # type: ignore[arg-type]
            who.tenant.tenant_id,
            status=None if status == "all" else status,
            limit=limit,
        )
        return out

    @app.post(
        "/v1/dlq/{dlq_id}/replay",
        response_model=DlqReplayOut,
        tags=["ops"],
        summary="Screen a dead-lettered message again (resolved when it now screens cleanly)",
        responses=errors(401, 404, 422, 429, 503),
    )
    async def dlq_replay(dlq_id: str, who: Who) -> dict[str, Any]:
        need_db()
        out: dict[str, Any] = await call(lambda: service.replay_dead_letter(who.tenant, dlq_id))
        return out

    @app.post(
        "/v1/results/{screening_id}/replay",
        response_model=ReplayOut,
        tags=["screening"],
        summary="Replay a stored screening with its recorded list versions (body = original input)",
        description=(
            "Send the original message again (same bytes; checked against the stored input "
            "hash). It is re-screened against the list versions recorded in the result and not "
            "persisted. The response says whether the decision is the same and which engine / "
            "config / rule / model versions differ (mixed-version deploys, L.14)."
        ),
        responses=errors(401, 404, 413, 415, 422, 429, 503),
        openapi_extra=REPLAY_BODY,
    )
    async def replay(
        screening_id: str,
        request: Request,
        who: Who,
        fmt: Annotated[Literal["MT", "MX", "ENTITY", "PAIR"], Query(alias="format")] = "MT",
    ) -> dict[str, Any]:
        need_db()
        body = await read_body(request, who.tenant, REPLAY_TYPES[fmt])
        out: dict[str, Any] = await call(
            lambda: service.replay_result(who.tenant, screening_id, body, fmt)
        )
        return out

    # ------------------------------------------------------------------ governance
    @app.get(
        "/v1/governance/proposals",
        response_model=list[Proposal],
        tags=["governance"],
        responses=errors(401, 422, 429, 503),
    )
    async def proposals(
        who: Who,
        status: Annotated[
            Literal["pending", "approved", "rejected", "applied"] | None, Query()
        ] = None,
    ) -> list[dict[str, Any]]:
        g = governance()
        out: list[dict[str, Any]] = await call(
            lambda: g.store.proposals(who.tenant.tenant_id, status=status)
        )
        return out

    @app.get(
        "/v1/governance/proposals/{proposal_id}",
        response_model=Proposal,
        tags=["governance"],
        responses=errors(401, 404, 422, 429, 503),
    )
    async def proposal(proposal_id: str, who: Who) -> dict[str, Any]:
        g = governance()
        p = await call(lambda: g.store.get_proposal(who.tenant.tenant_id, proposal_id))
        if p is None:
            raise HTTPException(404, "not found")
        out: dict[str, Any] = p
        return out

    @app.post(
        "/v1/governance/rule-mining/run",
        response_model=list[Proposal],
        tags=["governance"],
        summary="Mine dispositions for patterns and queue proposals (nothing is changed)",
        responses=errors(401, 404, 422, 429, 503),
    )
    async def run_rule_mining(who: Who) -> list[dict[str, Any]]:
        g = governance()
        out: list[dict[str, Any]] = await call(lambda: g.run_rule_mining(who.tenant.tenant_id))
        return out

    @app.post(
        "/v1/governance/parser-agent/run",
        response_model=list[Proposal],
        tags=["governance"],
        summary="Cluster dead-lettered parse failures into parser-fix proposals (PR only)",
        responses=errors(401, 404, 422, 429, 503),
    )
    async def run_parser_agent(who: Who) -> list[dict[str, Any]]:
        g = governance()
        out: list[dict[str, Any]] = await call(lambda: g.run_parser_agent(who.tenant.tenant_id))
        return out

    @app.post(
        "/v1/governance/proposals/{proposal_id}/review",
        response_model=Proposal,
        tags=["governance"],
        summary="Approve or reject a proposal (sensitivity-lowering ones need compliance)",
        responses=errors(401, 403, 404, 409, 415, 422, 429, 503),
        openapi_extra=_body(ReviewBody),
    )
    async def review(proposal_id: str, request: Request, who: Who) -> dict[str, Any]:
        body = await _json(request, who.tenant, ReviewBody)
        g = governance()
        out: dict[str, Any] = await call(
            lambda: g.review(
                who.tenant.tenant_id,
                proposal_id,
                reviewer_id=body.reviewer_id,
                approve=body.approve,
                reason=body.reason,
            )
        )
        return out

    @app.post(
        "/v1/governance/proposals/{proposal_id}/apply",
        response_model=ApplyResult,
        tags=["governance"],
        summary="Produce the approved config change (refused without the approval record)",
        responses=errors(401, 404, 409, 415, 422, 429, 503),
        openapi_extra=_body(ApplyBody),
    )
    async def apply(proposal_id: str, request: Request, who: Who) -> dict[str, Any]:
        body = await _json(request, who.tenant, ApplyBody)
        g = governance()
        out: dict[str, Any] = await call(
            lambda: g.apply(who.tenant.tenant_id, proposal_id, applied_by=body.applied_by)
        )
        return out

    # ------------------------------------------------------------------ models / config
    @app.get(
        "/v1/models",
        response_model=dict[str, Any],
        tags=["governance"],
        summary="Model registry: champion, challenger, versions and history per kind",
        responses=errors(401, 422, 429),
    )
    async def models(who: Who) -> dict[str, Any]:
        if registry is None:
            return {"scorer": None, "prompt": None}

        def build() -> dict[str, Any]:
            out = {}
            for kind in ("scorer", "prompt"):
                st = registry.state(kind)
                out[kind] = {
                    "champion": st["champion"],
                    "challenger": st["challenger"],
                    "previous": st["previous"],
                    "versions": registry.versions(kind),
                    "history": st["history"][-20:],
                }
            return out

        res: dict[str, Any] = await run_in_threadpool(build)
        return res

    @app.get(
        "/v1/config/versions",
        response_model=dict[str, Any],
        tags=["governance"],
        summary="Signed config versions recorded for this tenant",
        responses=errors(401, 422, 429, 503),
    )
    async def config_versions(who: Who) -> dict[str, Any]:
        from swift_screening.storage.phase3 import Phase3Store

        need_db()

        def build() -> dict[str, Any]:
            rows = Phase3Store(service.db).config_versions(who.tenant.tenant_id)  # type: ignore[arg-type]
            for r in rows:
                r.pop("config_json", None)
                r["created_at"] = str(r["created_at"])
            return {
                "active": who.tenant.config_version,
                "versions": rows,
                "signatures": config_manager.verify() if config_manager else None,
            }

        out: dict[str, Any] = await run_in_threadpool(build)
        return out

    @app.post(
        "/v1/config/approvals",
        response_model=dict[str, Any],
        status_code=201,
        tags=["governance"],
        summary="Record a compliance approval for a (sensitivity-lowering) config version",
        responses=errors(401, 403, 404, 415, 422, 429, 503),
        openapi_extra=_body(ConfigApprovalBody),
    )
    async def config_approval(request: Request, who: Who) -> dict[str, Any]:
        body = await _json(request, who.tenant, ConfigApprovalBody)
        manager = config_manager
        out: dict[str, Any] = await call(
            lambda: manager.approve(
                who.tenant.tenant_id, body.config_version, body.approver_id, body.reason
            )
        )
        return out

    async def _json(request: Request, tenant: TenantConfig, model: type[Any]) -> Any:
        raw = await read_body(request, tenant, {"application/json"})
        try:
            return model.model_validate_json(raw)
        except Exception as exc:
            raise HTTPException(422, f"invalid request: {exc}") from exc
