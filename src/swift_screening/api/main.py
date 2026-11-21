"""ASGI entry point: ``uvicorn swift_screening.api.main:app``."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import structlog
from fastapi import FastAPI

from swift_screening.adapters import PythonPolicyEngine
from swift_screening.api.app import create_app
from swift_screening.config.models import AppConfig, load_config
from swift_screening.config.versioning import ConfigManager
from swift_screening.decision.opa import OpaPolicyEngine
from swift_screening.evolution.registry import BrokenScorer, ModelRegistry
from swift_screening.health.alerts import OpsAlerts
from swift_screening.health.freshness import ListRefresher, load_sources
from swift_screening.lists.store import ListStore
from swift_screening.llm.providers import build_provider
from swift_screening.matching.scorer import load_scorer
from swift_screening.service import ScreeningService
from swift_screening.settings import Settings
from swift_screening.storage.db import Database


def configure_logging(json_logs: bool) -> None:
    processors: list[structlog.types.Processor] = [
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
    ]
    processors.append(
        structlog.processors.JSONRenderer() if json_logs else structlog.dev.ConsoleRenderer()
    )
    structlog.configure(
        processors=processors, wrapper_class=structlog.make_filtering_bound_logger(logging.INFO)
    )


def build_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    configure_logging(settings.log_json)
    if settings.database_url.startswith("sqlite:///"):
        Path(settings.database_url.removeprefix("sqlite:///")).parent.mkdir(
            parents=True, exist_ok=True
        )
    db = Database(settings.database_url)
    db.create_all()
    config = load_config(settings.config)
    llm = build_provider(
        settings.llm_provider,
        model=settings.llm_model,
        base_url=settings.llm_base_url,
        api_key=settings.llm_api_key,
        external=settings.llm_external,
    )
    alerts = OpsAlerts(db)
    registry = ModelRegistry(
        settings.registry_dir,
        db=db,
        alerts=alerts,
        approvers=lambda: sorted(
            {a for t in manager.current.tenants for a in t.governance.compliance_approvers}
        ),
    )
    scorer, challenger = _scorers(settings, registry, alerts)
    engines: dict[str, Any] = {}
    if settings.opa_url:
        engines["opa"] = OpaPolicyEngine(settings.opa_url, PythonPolicyEngine())
    service = ScreeningService(
        ListStore(settings.list_store),
        config,
        db,
        llm=llm,
        shadow_scorer=scorer,
        challenger_scorer=challenger,
        alerts=alerts,
        policy_engines=engines,
    )

    def swap(new: AppConfig) -> None:
        service.config = new
        app.state.config_holder["config"] = new  # what request authentication reads
        service.invalidate()

    manager = ConfigManager(
        settings.config,
        config,
        db=db,
        alerts=alerts,
        signing_key=settings.config_signing_key,
        on_swap=swap,
    )
    app = create_app(
        service,
        config,
        batch_workers=settings.batch_workers,
        api_tester=settings.api_tester,
        postman_dir=Path(settings.postman_dir),
        config_manager=manager,
        registry=registry,
        config_path=Path(settings.config),
    )
    runtime = Phase3Runtime(settings, service, manager, alerts)
    app.state.phase3 = runtime
    app.router.on_startup.append(runtime.start)
    app.router.on_shutdown.append(runtime.stop)
    return app


def _scorers(settings: Settings, registry: ModelRegistry, alerts: OpsAlerts) -> tuple[Any, Any]:
    """(champion, challenger) shadow scorers. An explicit model file wins; otherwise the
    registry's champion (None = the bundled default). A model that cannot be loaded becomes a
    BrokenScorer: screening then runs deterministic-only with SCORER_UNAVAILABLE (L.4)."""
    challenger = None
    try:
        challenger = registry.challenger_scorer()
    except Exception:
        challenger = None
    if settings.scorer_model_path:
        try:
            return load_scorer(settings.scorer_model_path), challenger
        except Exception as exc:
            alerts.raise_alert(
                "SCORER_UNAVAILABLE",
                f"scorer model {settings.scorer_model_path} cannot be loaded "
                f"({type(exc).__name__}); deterministic only",
                key="scorer_load:file",
                severity="critical",
            )
            return BrokenScorer(
                "file:" + Path(settings.scorer_model_path).name, str(exc)
            ), challenger
    try:
        return registry.champion_scorer(), challenger
    except Exception:
        return None, challenger


class Phase3Runtime:
    """Background self-healing tasks started with the server (all off unless configured):
    batch-job resume, the list refresher / SLA monitor and the config file watch."""

    def __init__(
        self,
        settings: Settings,
        service: ScreeningService,
        manager: ConfigManager,
        alerts: OpsAlerts,
    ) -> None:
        self.settings = settings
        self.service = service
        self.manager = manager
        self.alerts = alerts
        self.refresher: ListRefresher | None = None

    def start(self) -> None:
        try:
            self.manager.record(source="startup")
        except Exception as exc:  # never block start-up on bookkeeping
            structlog.get_logger("swift_screening").error(
                "config_record_failed", error_type=type(exc).__name__
            )
        if self.settings.list_refresh_minutes > 0:
            sources = load_sources(self.settings.list_sources) if self.settings.list_sources else []
            self.refresher = ListRefresher(
                self.service.store,
                sources,
                self.alerts,
                lambda: self.manager.current,
                on_change=self.service.invalidate,
            )
            self.refresher.start(self.settings.list_refresh_minutes * 60)
        if self.settings.config_reload_seconds > 0:
            self.manager.watch(self.settings.config_reload_seconds)

    def stop(self) -> None:
        if self.refresher is not None:
            self.refresher.stop()
        self.manager.stop()


def __getattr__(name: str) -> FastAPI:  # lazy so importing the module has no side effects
    if name == "app":
        return build_app()
    raise AttributeError(name)
