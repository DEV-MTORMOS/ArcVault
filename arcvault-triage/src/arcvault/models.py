"""Pydantic schemas for the three data contracts.

    InboundMessage   what arrives in data/inbox/          (§5.1)
    LLMAnalysis      the single object the model returns  (§5.2)
    TriageRecord     what the pipeline emits              (§5.3)

`LLMAnalysis` is deliberately forgiving about *shape* while staying strict
about *vocabulary*: it will repair casing, strip currency symbols, and demote
an unrecognised entity type to "other", but it will not invent a category. A
retry costs a round trip, so cheap deterministic normalisation happens here and
only genuine ambiguity is sent back to the model as a repair.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from .config import PIPELINE_VERSION, PROMPT_VERSION

Category = Literal[
    "Bug Report",
    "Feature Request",
    "Billing Issue",
    "Technical Question",
    "Incident/Outage",
]
PriorityLevel = Literal["Low", "Medium", "High"]
BlastRadius = Literal["single_user", "multiple_users", "all_users", "unknown"]
TimeSensitivity = Literal["immediate", "ongoing", "none"]
EntityType = Literal[
    "account_id",
    "invoice_number",
    "error_code",
    "amount",
    "timestamp",
    "product_area",
    "integration",
    "other",
]
Queue = Literal[
    "Engineering", "Product", "Billing", "IT/Security", "Support", "Human Escalation"
]

CATEGORIES: tuple[str, ...] = (
    "Bug Report",
    "Feature Request",
    "Billing Issue",
    "Technical Question",
    "Incident/Outage",
)

_CATEGORY_ALIASES = {
    "bug": "Bug Report",
    "bug report": "Bug Report",
    "feature": "Feature Request",
    "feature request": "Feature Request",
    "billing": "Billing Issue",
    "billing issue": "Billing Issue",
    "technical question": "Technical Question",
    "question": "Technical Question",
    "incident": "Incident/Outage",
    "outage": "Incident/Outage",
    "incident/outage": "Incident/Outage",
    "incident / outage": "Incident/Outage",
}
_PRIORITY_ALIASES = {
    "low": "Low",
    "medium": "Medium",
    "med": "Medium",
    "moderate": "Medium",
    "high": "High",
    "critical": "High",
    "urgent": "High",
    "p0": "High",
    "p1": "High",
}
_BLAST_ALIASES = {
    "single user": "single_user",
    "single_user": "single_user",
    "one user": "single_user",
    "multiple users": "multiple_users",
    "multiple_users": "multiple_users",
    "several users": "multiple_users",
    "all users": "all_users",
    "all_users": "all_users",
    "everyone": "all_users",
    "unknown": "unknown",
}
_TIME_ALIASES = {
    "immediate": "immediate",
    "now": "immediate",
    "ongoing": "ongoing",
    "continuous": "ongoing",
    "none": "none",
    "not time sensitive": "none",
}


def _norm(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().lower()


_UNSET = object()


def _map_enum(value: Any, aliases: dict[str, str], *, default: Any = _UNSET) -> Any:
    """Resolve a model-emitted enum value, falling back to `default`.

    With no `default`, an unrecognised value is passed through untouched. That
    is intentional: pydantic then raises, the validator error text goes into
    the repair prompt, and the model is told exactly which field it got wrong.
    """
    key = _norm(value)
    if key in aliases:
        return aliases[key]
    return value if default is _UNSET else default


_MONEY_RE = re.compile(r"-?\d+(?:[\d,]*\d)?(?:\.\d+)?")


def _parse_money(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text or _norm(text) in {"null", "none", "n/a", "na", "unknown"}:
        return None
    match = _MONEY_RE.search(text.replace(",", ""))
    return float(match.group()) if match else None


# --------------------------------------------------------------------------
# §5.1 input
# --------------------------------------------------------------------------
class InboundMessage(BaseModel):
    """One customer message as dropped into the inbox.

    `id` and `received_at` are optional; the pipeline fills them from a UUID
    and the source file's mtime respectively, and records a warning so the
    substitution is visible downstream.
    """

    id: str | None = None
    source: str | None = None
    received_at: datetime | None = None
    body: str = Field(min_length=1)

    @field_validator("received_at", mode="before")
    @classmethod
    def _parse_timestamp(cls, value: Any) -> Any:
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            return text.replace("Z", "+00:00")
        return value

    @field_validator("id", "source", mode="before")
    @classmethod
    def _blank_to_none(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value


KNOWN_SOURCES = {"Email", "Web Form", "Support Portal"}


# --------------------------------------------------------------------------
# §5.2 LLM output
# --------------------------------------------------------------------------
class Entity(BaseModel):
    type: EntityType
    value: str
    evidence: str = ""

    @field_validator("type", mode="before")
    @classmethod
    def _normalise_type(cls, value: Any) -> Any:
        key = _norm(value).replace(" ", "_").replace("-", "_")
        return key if key in set(EntityType.__args__) else "other"

    @field_validator("value", "evidence", mode="before")
    @classmethod
    def _stringify(cls, value: Any) -> Any:
        return "" if value is None else str(value)


class Urgency(BaseModel):
    level: PriorityLevel
    blast_radius: BlastRadius
    business_impact: str = ""
    time_sensitivity: TimeSensitivity
    evidence: list[str] = Field(default_factory=list)

    @field_validator("level", mode="before")
    @classmethod
    def _normalise_level(cls, value: Any) -> Any:
        return _map_enum(value, _PRIORITY_ALIASES)

    @field_validator("blast_radius", mode="before")
    @classmethod
    def _normalise_blast(cls, value: Any) -> Any:
        return _map_enum(value, _BLAST_ALIASES, default="unknown")

    @field_validator("time_sensitivity", mode="before")
    @classmethod
    def _normalise_time(cls, value: Any) -> Any:
        return _map_enum(value, _TIME_ALIASES, default="none")

    @field_validator("evidence", mode="before")
    @classmethod
    def _coerce_evidence(cls, value: Any) -> Any:
        if value is None:
            return []
        if isinstance(value, str):
            return [value]
        return [str(item) for item in value]


class Monetary(BaseModel):
    """Raw figures only.

    The $500 escalation rule is evaluated in `rules.py`, not by the model, so
    that the threshold can move without a prompt change. See PROMPTS.md.
    """

    disputed_amount: float | None = None
    expected_amount: float | None = None
    charged_amount: float | None = None
    currency: str | None = None

    @field_validator(
        "disputed_amount", "expected_amount", "charged_amount", mode="before"
    )
    @classmethod
    def _normalise_amount(cls, value: Any) -> Any:
        return _parse_money(value)

    @field_validator("currency", mode="before")
    @classmethod
    def _normalise_currency(cls, value: Any) -> Any:
        text = str(value or "").strip().upper()
        if text in {"", "NULL", "NONE", "N/A"}:
            return None
        return {"$": "USD", "£": "GBP", "€": "EUR"}.get(text, text)


class LLMAnalysis(BaseModel):
    """The complete, and only, LLM response object."""

    category: Category
    priority_signal: PriorityLevel
    confidence: float = Field(ge=0.0, le=1.0)
    category_rationale: str = ""
    core_issue: str = ""
    entities: list[Entity] = Field(default_factory=list)
    urgency: Urgency
    monetary: Monetary = Field(default_factory=Monetary)
    summary: str = ""
    secondary_category: Category | None = None

    @field_validator("category", mode="before")
    @classmethod
    def _normalise_category(cls, value: Any) -> Any:
        return _map_enum(value, _CATEGORY_ALIASES)

    @field_validator("secondary_category", mode="before")
    @classmethod
    def _normalise_secondary(cls, value: Any) -> Any:
        # A bad secondary must not invalidate an otherwise good response.
        if value is None or _norm(value) in {"", "null", "none", "n/a"}:
            return None
        return _map_enum(value, _CATEGORY_ALIASES, default=None)

    @field_validator("priority_signal", mode="before")
    @classmethod
    def _normalise_priority(cls, value: Any) -> Any:
        return _map_enum(value, _PRIORITY_ALIASES)

    @field_validator("confidence", mode="before")
    @classmethod
    def _normalise_confidence(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = _parse_money(value)
        if value is None:
            return value
        number = float(value)
        if 1.0 < number <= 100.0:  # model emitted a percentage
            number /= 100.0
        return round(min(max(number, 0.0), 1.0), 2)

    @field_validator("entities", mode="before")
    @classmethod
    def _coerce_entities(cls, value: Any) -> Any:
        return [] if value is None else value


# --------------------------------------------------------------------------
# §5.3 final record
# --------------------------------------------------------------------------
class Classification(BaseModel):
    category: str
    priority: PriorityLevel
    confidence: float
    category_rationale: str = ""
    secondary_category: str | None = None


class Enrichment(BaseModel):
    core_issue: str = ""
    entities: list[Entity] = Field(default_factory=list)
    urgency: dict[str, Any] = Field(default_factory=dict)
    monetary: dict[str, Any] = Field(default_factory=dict)


class Routing(BaseModel):
    intended_queue: Queue
    final_queue: Queue
    routing_rule_id: str


class EscalationReason(BaseModel):
    code: str
    detail: str


class Escalation(BaseModel):
    escalated: bool = False
    reasons: list[EscalationReason] = Field(default_factory=list)


class Processing(BaseModel):
    attempts: int = 0
    latency_ms: int = 0
    warnings: list[str] = Field(default_factory=list)


class TriageRecord(BaseModel):
    record_id: str
    source_file: str
    source: str | None
    received_at: str | None
    processed_at: str
    pipeline_version: str = PIPELINE_VERSION
    prompt_version: str = PROMPT_VERSION
    model: str
    raw_message: str
    classification: Classification
    enrichment: Enrichment
    routing: Routing
    escalation: Escalation
    summary: str = ""
    processing: Processing


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )
