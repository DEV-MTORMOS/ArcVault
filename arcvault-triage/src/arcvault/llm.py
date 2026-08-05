"""The LLM boundary: one Groq call per message, with retry and repair.

Everything that can fail because a network or a language model is involved is
contained in this module. It either returns a validated `LLMAnalysis` or
raises `LLMFailure`; the pipeline converts the latter into an E6 escalation
record rather than dropping the message.

Offline mode replays recorded responses keyed by a hash of the message body.
It exists so the pipeline is runnable without credentials -- it is
reproducibility, not a simulation of the model.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .config import Settings
from .models import InboundMessage, LLMAnalysis
from .prompts import SYSTEM_PROMPT, build_repair_message, build_user_message

_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)


class LLMFailure(RuntimeError):
    """Raised when no valid analysis could be obtained. Becomes E6."""

    def __init__(self, detail: str, *, attempts: int, warnings: list[str]) -> None:
        super().__init__(detail)
        self.detail = detail
        self.attempts = attempts
        self.warnings = warnings


@dataclass
class AnalysisResult:
    analysis: LLMAnalysis
    attempts: int
    latency_ms: int
    raw_response: str
    warnings: list[str] = field(default_factory=list)


def fixture_key(body: str) -> str:
    """Stable fixture filename for a message body."""
    normalised = re.sub(r"\s+", " ", body or "").strip()
    return hashlib.sha256(normalised.encode("utf-8")).hexdigest()


def _extract_json(text: str) -> dict[str, Any]:
    """Parse the response body, tolerating a stray markdown fence.

    Stripping a fence locally costs nothing; spending a repair round trip on
    three backticks would be wasteful.
    """
    candidate = _FENCE_RE.sub("", (text or "").strip())
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError:
        start, end = candidate.find("{"), candidate.rfind("}")
        if start == -1 or end <= start:
            raise
        parsed = json.loads(candidate[start : end + 1])
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected a JSON object, got {type(parsed).__name__}.")
    return parsed


def _client(settings: Settings):
    from groq import Groq

    if not settings.api_key:
        raise LLMFailure(
            "GROQ_API_KEY is not set. Use --offline to replay recorded fixtures.",
            attempts=0,
            warnings=[],
        )
    return Groq(api_key=settings.api_key, timeout=settings.request_timeout)


def _retry_after_seconds(exc: Any) -> float | None:
    response = getattr(exc, "response", None)
    header = getattr(response, "headers", {}) or {}
    raw = header.get("retry-after") or header.get("Retry-After")
    try:
        return float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _backoff(attempt: int) -> float:
    """~1s, 2s, 4s with jitter, so retries from parallel runs do not align."""
    base = 2.0 ** (attempt - 1)
    return base + random.uniform(0.0, 0.3 * base)


def _sleep(seconds: float) -> None:  # seam for tests
    time.sleep(seconds)


# --------------------------------------------------------------------------
# offline replay
# --------------------------------------------------------------------------
def _load_fixture(body: str, fixtures_dir: Path) -> dict[str, Any]:
    path = fixtures_dir / f"{fixture_key(body)}.json"
    if not path.exists():
        raise LLMFailure(
            f"No offline fixture for this message (expected {path.name}). "
            "Run `record-fixtures` with a GROQ_API_KEY to capture one.",
            attempts=0,
            warnings=[],
        )
    return json.loads(path.read_text(encoding="utf-8"))


def _analyse_offline(
    message: InboundMessage, settings: Settings
) -> AnalysisResult:
    started = time.perf_counter()
    payload = _load_fixture(message.body, settings.fixtures_dir)
    # Recorded fixtures store the raw model response under "response"; older
    # or hand-written ones may be the analysis object itself.
    raw = payload.get("response", payload)
    try:
        analysis = LLMAnalysis.model_validate(raw)
    except ValidationError as exc:
        raise LLMFailure(
            f"Recorded fixture is not schema-valid: {exc}", attempts=1, warnings=[]
        ) from exc
    return AnalysisResult(
        analysis=analysis,
        attempts=1,
        latency_ms=int((time.perf_counter() - started) * 1000),
        raw_response=json.dumps(raw),
        warnings=["Offline mode: replayed a recorded response, no model was called."],
    )


# --------------------------------------------------------------------------
# live call
# --------------------------------------------------------------------------
def _complete(client: Any, settings: Settings, messages: list[dict[str, str]]) -> str:
    response = client.chat.completions.create(
        model=settings.model,
        messages=messages,
        temperature=settings.temperature,
        response_format={"type": "json_object"},
    )
    return response.choices[0].message.content or ""


def analyse(
    message: InboundMessage, settings: Settings, *, offline: bool = False
) -> AnalysisResult:
    """Classify, enrich, and summarise one message in a single call.

    Attempts are capped at `settings.max_attempts` in total -- transport
    retries and schema repairs draw on the same budget, because from the
    caller's point of view they are the same thing: another chance to get a
    usable answer before the message goes to a human.
    """
    if offline:
        return _analyse_offline(message, settings)

    from groq import (
        APIConnectionError,
        APIStatusError,
        APITimeoutError,
        AuthenticationError,
        PermissionDeniedError,
        RateLimitError,
    )

    client = _client(settings)
    conversation: list[dict[str, str]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": build_user_message(message)},
    ]

    warnings: list[str] = []
    started = time.perf_counter()
    last_error = "unknown error"

    for attempt in range(1, settings.max_attempts + 1):
        try:
            raw_response = _complete(client, settings, conversation)
        except (AuthenticationError, PermissionDeniedError) as exc:
            # Credentials will not fix themselves; burning retries is pointless.
            raise LLMFailure(
                f"Groq rejected the credentials: {exc}",
                attempts=attempt,
                warnings=warnings,
            ) from exc
        except RateLimitError as exc:
            last_error = f"rate limited: {exc}"
            delay = _retry_after_seconds(exc) or _backoff(attempt)
        except (APIConnectionError, APITimeoutError) as exc:
            last_error = f"transport error: {exc}"
            delay = _backoff(attempt)
        except APIStatusError as exc:
            status = getattr(exc, "status_code", 0)
            if status < 500:
                raise LLMFailure(
                    f"Groq returned a non-retryable {status}: {exc}",
                    attempts=attempt,
                    warnings=warnings,
                ) from exc
            last_error = f"server error {status}: {exc}"
            delay = _backoff(attempt)
        else:
            # Got a response body; now see whether it is usable.
            try:
                return AnalysisResult(
                    analysis=LLMAnalysis.model_validate(_extract_json(raw_response)),
                    attempts=attempt,
                    latency_ms=int((time.perf_counter() - started) * 1000),
                    raw_response=raw_response,
                    warnings=warnings,
                )
            except (ValidationError, ValueError, json.JSONDecodeError) as exc:
                last_error = f"schema/JSON error: {exc}"
                warnings.append(f"Attempt {attempt} returned an invalid payload; repairing.")
                conversation.extend(
                    [
                        {"role": "assistant", "content": raw_response},
                        {
                            "role": "user",
                            "content": build_repair_message(raw_response, str(exc)),
                        },
                    ]
                )
                continue  # repair immediately, no backoff -- nothing to wait for

        warnings.append(f"Attempt {attempt} failed ({last_error}); retrying in {delay:.1f}s.")
        if attempt < settings.max_attempts:
            _sleep(delay)

    raise LLMFailure(
        f"No valid analysis after {settings.max_attempts} attempts. Last error: {last_error}",
        attempts=settings.max_attempts,
        warnings=warnings,
    )
