"""Tenant configuration. Every result records the ``config_version`` (hash of the tenant config)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

Action = Literal["REVIEW", "BLOCK"]


class Thresholds(BaseModel):
    review: float = Field(0.82, ge=0.5, le=1.0)  # also the recall floor in Phase 1
    block: float = Field(0.98, ge=0.5, le=1.01)  # >1.0 disables name-based auto-block
    # Name-only auto-BLOCK also needs this many distinctive words in the matched list name.
    # Shorter names ("Mohammed Ahmed", "Global Trading") are common and go to REVIEW.
    block_min_name_tokens: int = Field(3, ge=1, le=10)

    @model_validator(mode="after")
    def _order(self) -> Thresholds:
        if self.block < self.review:
            raise ValueError("block threshold must be >= review threshold")
        return self


class EmbargoCountry(BaseModel):
    code: str
    names: list[str] = Field(default_factory=list)
    action: Action = "BLOCK"

    @field_validator("code")
    @classmethod
    def _iso2(cls, v: str) -> str:
        if len(v) != 2 or not v.isalpha():
            raise ValueError("country code must be ISO 3166-1 alpha-2")
        return v.upper()


class EmbargoRegion(BaseModel):
    id: str
    country: str | None = None
    names: list[str]
    action: Action = "REVIEW"


class ListSettings(BaseModel):
    enabled: list[str] = Field(default_factory=lambda: ["OFAC_SDN", "UN_CONSOLIDATED", "EU_FSF"])
    required: list[str] = Field(default_factory=list)  # missing => LIST_UNAVAILABLE (REVIEW)
    sla_hours: dict[str, float] = Field(default_factory=dict)
    default_sla_hours: float = 36.0
    stale_action: Literal["hold", "flag"] = "hold"

    def sla_for(self, list_id: str) -> float:
        return self.sla_hours.get(list_id, self.default_sla_hours)


class LLMSettings(BaseModel):
    """Phase 2 LLM features. Everything is off by default: nothing needs an LLM to run."""

    extract: bool = False  # LLM/NER extraction on free text, in addition to the rules
    explain: bool = False  # LLM explanations (evidence-guarded) on /v1/results/{id}/explain
    # Payment data may only reach a provider outside the deployment if this is true.
    allow_external: bool = False
    timeout_ms: int = Field(1500, ge=100, le=30000)
    # flag: add LLM_UNAVAILABLE_FREE_TEXT only; hold: also force at least REVIEW.
    unavailable_action: Literal["flag", "hold"] = "flag"
    max_free_text_chars: int = Field(4000, ge=100, le=50000)


class SemanticSettings(BaseModel):
    enabled: bool = False
    min_similarity: float = Field(0.80, ge=0.5, le=1.0)
    top_k: int = Field(3, ge=1, le=20)
    acronyms: bool = True  # "ZIH" -> "Zarkhov Industrial Holdings" (whole-field, orgs only)


class ScorerSettings(BaseModel):
    # Phase 2 is shadow-only: the score is logged and shown, never changes the decision.
    mode: Literal["off", "shadow"] = "off"
    suppress_below: float = Field(0.25, ge=0.0, le=1.0)  # "would suppress" in shadow reports


class CaseSettings(BaseModel):
    enabled: bool = True  # REVIEW/BLOCK results open an alert (needs a database)
    sla_hours: float = Field(24.0, gt=0)
    # False-positive dispositions on hits scoring at/above this need a second approver.
    # None = the tenant's block threshold.
    four_eyes_min_score: float | None = None


class BatchSettings(BaseModel):
    max_items: int = Field(10_000, ge=1, le=100_000)
    max_body_bytes: int = Field(25_000_000, ge=1000)
    webhook_secret: str | None = None  # HMAC-SHA256 key; excluded from config_version
    webhook_allowed_hosts: list[str] = Field(default_factory=list)  # empty = webhooks off
    webhook_max_attempts: int = Field(5, ge=1, le=20)
    webhook_backoff_s: float = Field(1.0, ge=0.0, le=300)
    webhook_timeout_s: float = Field(5.0, gt=0, le=60)


class TranslationSettings(BaseModel):
    # flag: TRUNCATION_DETECTED only; hold: also force at least REVIEW.
    truncation_action: Literal["flag", "hold"] = "flag"


class DlqSettings(BaseModel):
    """Phase 3 dead-letter queue for messages that fail parsing or screening (L.9)."""

    enabled: bool = True
    # Keep the raw body so the message can be replayed after a parser fix. Dropped as soon as
    # the message is resolved or at retention expiry; never stored for stateless tenants.
    store_body: bool = True
    alert_after: int = Field(3, ge=1, le=1000)  # attempts before a "poison message" alert
    retention_days: int = Field(14, ge=1, le=3650)


class GovernanceSettings(BaseModel):
    """Who may approve changes that lower sensitivity (Agent.md section 0.8, M.5)."""

    compliance_approvers: list[str] = Field(default_factory=list)
    # Rule mining: minimum dispositions supporting a pattern before a proposal is written.
    min_support: int = Field(3, ge=1, le=1000)


class DriftSettings(BaseModel):
    """Phase 3 drift monitoring per corridor and message type (M.3)."""

    alert_rate_ratio: float = Field(2.0, gt=1.0, le=100.0)  # current / baseline alert rate
    min_volume: int = Field(20, ge=1)  # screenings needed in both windows to judge a segment
    psi_threshold: float = Field(0.25, gt=0.0, le=10.0)  # risk-score distribution shift
    hit_mix_threshold: float = Field(0.3, gt=0.0, le=1.0)  # Jensen-Shannon distance


class PolicySettings(BaseModel):
    """Which PolicyEngine decides. ``opa`` needs an OPA server (SWIFT_SCREENING_OPA_URL)."""

    engine: Literal["python", "opa"] = "python"


# Phase 2 sections are left out of config_version while they hold their defaults, so every
# Phase 1 tenant keeps the same config_version (and idempotency keys) after the upgrade.
# Phase 3 sections follow the same rule.
PHASE2_SECTIONS = (
    "llm",
    "semantic",
    "scorer",
    "cases",
    "batch",
    "translation",
    "dlq",
    "governance",
    "drift",
    "policy",
)


class TenantConfig(BaseModel):
    tenant_id: str
    name: str = ""
    api_key_sha256: list[str] = Field(default_factory=list)
    thresholds: Thresholds = Field(default_factory=Thresholds)
    lists: ListSettings = Field(default_factory=ListSettings)
    embargo_countries: list[EmbargoCountry] = Field(default_factory=list)
    embargo_regions: list[EmbargoRegion] = Field(default_factory=list)
    identifier_hit_action: Action = "BLOCK"
    pep_action: Action = "REVIEW"
    internal_list_action: Action = "REVIEW"
    stateless: bool = False
    public_mode: bool = False  # score bucketing: decision only, no exact scores
    rate_limit_per_minute: int = 600
    max_body_bytes: int = 1_000_000
    screening_timeout_ms: int = 3000
    llm: LLMSettings = Field(default_factory=LLMSettings)
    semantic: SemanticSettings = Field(default_factory=SemanticSettings)
    scorer: ScorerSettings = Field(default_factory=ScorerSettings)
    cases: CaseSettings = Field(default_factory=CaseSettings)
    batch: BatchSettings = Field(default_factory=BatchSettings)
    translation: TranslationSettings = Field(default_factory=TranslationSettings)
    dlq: DlqSettings = Field(default_factory=DlqSettings)
    governance: GovernanceSettings = Field(default_factory=GovernanceSettings)
    drift: DriftSettings = Field(default_factory=DriftSettings)
    policy: PolicySettings = Field(default_factory=PolicySettings)

    @property
    def four_eyes_min_score(self) -> float:
        v = self.cases.four_eyes_min_score
        return self.thresholds.block if v is None else v

    @property
    def config_version(self) -> str:
        data = self.model_dump(mode="json", exclude={"api_key_sha256", "name"})
        data["batch"].pop("webhook_secret", None)  # a secret, not behaviour
        for section in PHASE2_SECTIONS:
            default = type(getattr(self, section))().model_dump(mode="json")
            default.pop("webhook_secret", None)
            if data[section] == default:
                del data[section]
        digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
        return f"cfg-{digest[:12]}"


class AppConfig(BaseModel):
    tenants: list[TenantConfig]

    @model_validator(mode="after")
    def _unique(self) -> AppConfig:
        ids = [t.tenant_id for t in self.tenants]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate tenant_id")
        keys = [k for t in self.tenants for k in t.api_key_sha256]
        if len(keys) != len(set(keys)):
            raise ValueError("an API key hash is assigned to more than one tenant")
        return self

    def tenant(self, tenant_id: str) -> TenantConfig | None:
        return next((t for t in self.tenants if t.tenant_id == tenant_id), None)

    def tenant_for_key(self, api_key: str) -> TenantConfig | None:
        digest = hashlib.sha256(api_key.encode()).hexdigest()
        return next((t for t in self.tenants if digest in t.api_key_sha256), None)


def load_config(path: str | Path) -> AppConfig:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    defaults = raw.get("defaults", {}) if isinstance(raw, dict) else {}
    tenants = []
    for t in raw.get("tenants", []):
        merged = {**defaults, **t}
        tenants.append(TenantConfig.model_validate(merged))
    return AppConfig(tenants=tenants)


def hash_api_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()
