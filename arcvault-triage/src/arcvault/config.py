"""Environment loading, tunable thresholds, and the filesystem layout.

Every path the pipeline touches is resolved here so that the directory
structure has exactly one definition. Thresholds live here rather than inline
in `rules.py` because they are the numbers most likely to be tuned against
observed reviewer agreement -- see ARCHITECTURE.md, "Production scale".
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PIPELINE_VERSION = "1.0.0"
PROMPT_VERSION = "2026-02-triage-v1"

# Groq deprecates and rotates hosted models. This default was current at build
# time; `record-fixtures` verifies it against the live /models endpoint before
# spending a request, and the value is overridable with GROQ_MODEL.
DEFAULT_MODEL = "llama-3.3-70b-versatile"

REPO_ROOT = Path(__file__).resolve().parents[2]

# Queue -> the environment variable holding that queue's webhook receiver.
# A queue whose variable is unset simply has no webhook sink: the JSONL files
# under data/output are the system of record either way, so an unconfigured
# receiver is a logged skip, not a failure. See webhooks.py.
QUEUE_WEBHOOK_ENV: dict[str, str] = {
    "Engineering": "WEBHOOK_ENGINEERING",
    "Product": "WEBHOOK_PRODUCT",
    "Billing": "WEBHOOK_BILLING",
    "IT/Security": "WEBHOOK_IT_SECURITY",
    "Support": "WEBHOOK_SUPPORT",
}

# Escalated records go here in addition to their queue receiver, mirroring the
# way they land in both records.jsonl and escalation.jsonl.
ESCALATION_WEBHOOK_ENV = "WEBHOOK_ESCALATION"


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError as exc:  # pragma: no cover - operator error
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc


def _env_int(name: str, default: int) -> int:
    return int(_env_float(name, float(default)))


def _env_url(name: str) -> str | None:
    """A webhook endpoint, or None when the variable is absent or blank."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return None
    if not raw.startswith(("http://", "https://")):  # pragma: no cover - operator error
        raise ValueError(f"{name} must be an http(s) URL, got {raw!r}")
    return raw


@dataclass(frozen=True)
class Settings:
    """Resolved configuration for one process."""

    data_dir: Path
    samples_dir: Path
    fixtures_dir: Path

    api_key: str | None
    model: str
    temperature: float
    max_attempts: int
    request_timeout: float

    confidence_threshold: float
    billing_escalation_usd: float

    settle_poll_seconds: float
    settle_stable_polls: int

    # Only the queues that actually have a receiver configured.
    webhook_urls: dict[str, str]
    escalation_webhook: str | None
    webhook_max_attempts: int
    webhook_timeout: float

    # --- derived paths -------------------------------------------------
    @property
    def inbox(self) -> Path:
        return self.data_dir / "inbox"

    @property
    def processing(self) -> Path:
        return self.data_dir / "processing"

    @property
    def backup(self) -> Path:
        return self.data_dir / "backup"

    @property
    def failed(self) -> Path:
        return self.data_dir / "failed"

    @property
    def output_dir(self) -> Path:
        return self.data_dir / "output"

    @property
    def records_jsonl(self) -> Path:
        return self.output_dir / "records.jsonl"

    @property
    def records_json(self) -> Path:
        return self.output_dir / "records.json"

    @property
    def escalation_jsonl(self) -> Path:
        return self.output_dir / "escalation.jsonl"

    @property
    def processed_index(self) -> Path:
        return self.output_dir / ".processed_index.json"

    @property
    def webhook_log(self) -> Path:
        """One line per delivery attempt, so a silent receiver is visible."""
        return self.output_dir / "webhook_deliveries.jsonl"

    @property
    def webhooks_configured(self) -> bool:
        return bool(self.webhook_urls) or self.escalation_webhook is not None

    def ensure_dirs(self) -> None:
        for path in (
            self.inbox,
            self.processing,
            self.backup,
            self.failed,
            self.output_dir,
            self.fixtures_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)

    @classmethod
    def load(cls, *, data_dir: Path | None = None) -> Settings:
        load_dotenv(REPO_ROOT / ".env", override=False)
        resolved_data = data_dir or Path(
            os.getenv("ARCVAULT_DATA_DIR") or (REPO_ROOT / "data")
        )
        return cls(
            data_dir=Path(resolved_data).resolve(),
            samples_dir=REPO_ROOT / "samples",
            fixtures_dir=REPO_ROOT / "fixtures" / "llm",
            api_key=(os.getenv("GROQ_API_KEY") or "").strip() or None,
            model=(os.getenv("GROQ_MODEL") or "").strip() or DEFAULT_MODEL,
            temperature=_env_float("ARCVAULT_TEMPERATURE", 0.0),
            max_attempts=_env_int("ARCVAULT_MAX_ATTEMPTS", 3),
            request_timeout=_env_float("ARCVAULT_REQUEST_TIMEOUT", 60.0),
            confidence_threshold=_env_float("ARCVAULT_CONFIDENCE_THRESHOLD", 0.70),
            billing_escalation_usd=_env_float("ARCVAULT_BILLING_ESCALATION_USD", 500.0),
            settle_poll_seconds=_env_float("ARCVAULT_SETTLE_POLL_SECONDS", 0.5),
            settle_stable_polls=_env_int("ARCVAULT_SETTLE_STABLE_POLLS", 2),
            webhook_urls={
                queue: url
                for queue, env_name in QUEUE_WEBHOOK_ENV.items()
                if (url := _env_url(env_name)) is not None
            },
            escalation_webhook=_env_url(ESCALATION_WEBHOOK_ENV),
            webhook_max_attempts=_env_int("ARCVAULT_WEBHOOK_MAX_ATTEMPTS", 3),
            webhook_timeout=_env_float("ARCVAULT_WEBHOOK_TIMEOUT", 10.0),
        )
