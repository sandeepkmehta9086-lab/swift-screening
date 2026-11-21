from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SWIFT_SCREENING_", env_file=".env", extra="ignore"
    )

    config: str = "config/tenants.example.yaml"
    database_url: str = "sqlite:///./data/screening.db"
    list_store: str = "./data/lists"
    log_json: bool = True
    # Phase 2 AI layer. "null" (default) means no LLM: every LLM feature degrades to rules.
    # anthropic | openai-compatible | local-heuristic | null
    llm_provider: str = "null"
    llm_model: str | None = None
    llm_base_url: str | None = None
    llm_api_key: str | None = None  # read from SWIFT_SCREENING_LLM_API_KEY; never logged
    llm_external: bool | None = None  # override external/internal detection
    scorer_model_path: str | None = None  # precision scorer JSON (default: bundled model)
    batch_workers: int = 2
    # Browser API tester at "/" running the Postman collections in `postman_dir` (relative to
    # the working directory). It shows the environment files' values: turn off in production.
    api_tester: bool = True
    postman_dir: str = "postman"
    # Phase 3 (self-healing and evolution). All optional; defaults change no Phase 1/2 behaviour.
    registry_dir: str = "./data/registry"  # model registry (champion / challenger)
    list_sources: str | None = None  # YAML of list sources for the scheduled refresher
    list_refresh_minutes: float = 0.0  # 0 = no background refresh / SLA monitor
    config_reload_seconds: float = 0.0  # 0 = no config file watch (CLI/API reload still work)
    config_signing_key: str | None = None  # HMAC key for signed config versions; never logged
    opa_url: str | None = None  # OPA server for tenants with policy.engine: opa
