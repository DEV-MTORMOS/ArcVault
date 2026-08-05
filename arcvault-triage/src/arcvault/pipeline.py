"""Orchestration for one source file: parse, analyse, decide, emit.

The pipeline is deliberately thin. It owns no decisions -- `llm.py` produces
the analysis, `rules.py` makes every routing and escalation call, and this
module's job is to sequence them, attach provenance, and make sure a message
always produces a record. A message that cannot be processed is itself an
escalation (E6); nothing is ever silently dropped.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from pydantic import ValidationError

from .config import PIPELINE_VERSION, PROMPT_VERSION, Settings
from .llm import AnalysisResult, LLMFailure, analyse
from .models import (
    KNOWN_SOURCES,
    Classification,
    Enrichment,
    Escalation,
    EscalationReason,
    InboundMessage,
    LLMAnalysis,
    Processing,
    Routing,
    TriageRecord,
    utc_now_iso,
)
from .rules import apply_rules
from .webhooks import Delivery, deliver_records


class SourceFileError(ValueError):
    """The file is not a usable message. Sends the file to failed/."""


@dataclass
class FileOutcome:
    records: list[TriageRecord] = field(default_factory=list)
    permanent_failure: str | None = None


# --------------------------------------------------------------------------
# parsing
# --------------------------------------------------------------------------
def load_messages(path: Path) -> tuple[list[InboundMessage], list[list[str]]]:
    """Parse one file into messages, accepting a single object or an array.

    Returns the messages alongside per-message warnings, so that substituted
    values (a generated id, an mtime-derived timestamp) stay visible on the
    record instead of quietly looking like customer-supplied data.
    """
    try:
        # utf-8-sig, not utf-8: an editor or a PowerShell redirect writes a BOM,
        # and json.loads will not look past one. Nothing else here can see the
        # difference, so the tolerant read costs nothing.
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SourceFileError(f"Could not read JSON from {path.name}: {exc}") from exc

    items = payload if isinstance(payload, list) else [payload]
    if not items:
        raise SourceFileError(f"{path.name} contains no messages.")

    mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    messages: list[InboundMessage] = []
    warnings: list[list[str]] = []

    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise SourceFileError(
                f"{path.name}[{index}] is a {type(item).__name__}, expected an object."
            )
        try:
            message = InboundMessage.model_validate(item)
        except ValidationError as exc:
            raise SourceFileError(f"{path.name}[{index}] is not a valid message: {exc}") from exc

        notes: list[str] = []
        if message.id is None:
            message.id = f"msg-{uuid.uuid4().hex[:12]}"
            notes.append(f"No id in source; generated {message.id}.")
        if message.received_at is None:
            message.received_at = mtime
            notes.append("No received_at in source; used the source file mtime.")
        if message.source is None:
            notes.append("No source channel in source file.")
        elif message.source not in KNOWN_SOURCES:
            notes.append(
                f"Unrecognised source channel {message.source!r}; recorded verbatim."
            )

        messages.append(message)
        warnings.append(notes)

    return messages, warnings


# --------------------------------------------------------------------------
# record assembly
# --------------------------------------------------------------------------
def build_record(
    message: InboundMessage,
    analysis: LLMAnalysis | None,
    settings: Settings,
    *,
    source_file: str,
    attempts: int,
    latency_ms: int,
    warnings: list[str],
    pipeline_error: str | None = None,
) -> TriageRecord:
    """Assemble the final record from the analysis plus the rules outcome."""
    outcome = apply_rules(
        analysis,
        message.body,
        confidence_threshold=settings.confidence_threshold,
        billing_threshold=settings.billing_escalation_usd,
        pipeline_error=pipeline_error,
    )

    classification = Classification(
        category=analysis.category if analysis else "Unclassified",
        priority=outcome.priority,
        confidence=analysis.confidence if analysis else 0.0,
        category_rationale=(
            analysis.category_rationale
            if analysis
            else "Not classified: the analysis step did not produce a valid result."
        ),
        secondary_category=analysis.secondary_category if analysis else None,
    )

    enrichment = Enrichment(
        core_issue=analysis.core_issue if analysis else "",
        entities=list(analysis.entities) if analysis else [],
        urgency=analysis.urgency.model_dump() if analysis else {},
        monetary=analysis.monetary.model_dump() if analysis else {},
    )

    summary = (
        analysis.summary
        if analysis
        else (
            "Automated triage failed for this message; it is queued for human "
            "review with the original text preserved."
        )
    )

    return TriageRecord(
        record_id=message.id or f"msg-{uuid.uuid4().hex[:12]}",
        source_file=source_file,
        source=message.source,
        received_at=(
            message.received_at.astimezone(timezone.utc)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
            if message.received_at
            else None
        ),
        processed_at=utc_now_iso(),
        pipeline_version=PIPELINE_VERSION,
        prompt_version=PROMPT_VERSION,
        model=settings.model,
        raw_message=message.body,
        classification=classification,
        enrichment=enrichment,
        routing=Routing(
            intended_queue=outcome.intended_queue,
            final_queue=outcome.final_queue,
            routing_rule_id=outcome.routing_rule_id,
        ),
        escalation=Escalation(
            escalated=outcome.escalated,
            reasons=[
                EscalationReason(code=reason.code, detail=reason.detail)
                for reason in outcome.reasons
            ],
        ),
        summary=summary,
        processing=Processing(
            attempts=attempts,
            latency_ms=latency_ms,
            warnings=warnings + outcome.warnings,
        ),
    )


def process_message(
    message: InboundMessage,
    settings: Settings,
    *,
    source_file: str,
    warnings: list[str] | None = None,
    offline: bool = False,
) -> TriageRecord:
    """One message in, one record out. Never raises for an LLM problem."""
    started = time.perf_counter()
    notes = list(warnings or [])

    try:
        result: AnalysisResult = analyse(message, settings, offline=offline)
    except LLMFailure as exc:
        notes.extend(exc.warnings)
        notes.append(f"LLM step failed permanently: {exc.detail}")
        return build_record(
            message,
            None,
            settings,
            source_file=source_file,
            attempts=max(exc.attempts, 1),
            latency_ms=int((time.perf_counter() - started) * 1000),
            warnings=notes,
            pipeline_error=exc.detail,
        )

    notes.extend(result.warnings)
    return build_record(
        message,
        result.analysis,
        settings,
        source_file=source_file,
        attempts=result.attempts,
        latency_ms=int((time.perf_counter() - started) * 1000),
        warnings=notes,
    )


def process_file(
    path: Path, settings: Settings, *, source_label: str | None = None, offline: bool = False
) -> FileOutcome:
    """Process every message in one source file."""
    label = source_label or path.name
    try:
        messages, per_message_warnings = load_messages(path)
    except SourceFileError as exc:
        return FileOutcome(permanent_failure=str(exc))

    records = [
        process_message(
            message,
            settings,
            source_file=label,
            warnings=notes,
            offline=offline,
        )
        for message, notes in zip(messages, per_message_warnings)
    ]
    failed = any(
        reason.code == "E6" for record in records for reason in record.escalation.reasons
    )
    return FileOutcome(
        records=records,
        permanent_failure="one or more messages failed analysis" if failed else None,
    )


# --------------------------------------------------------------------------
# output sinks
# --------------------------------------------------------------------------
def _append_jsonl(path: Path, record: TriageRecord) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record.model_dump(mode="json"), ensure_ascii=False) + "\n")


def write_records(records: list[TriageRecord], settings: Settings) -> None:
    """Append to the JSONL sinks, then rebuild the pretty array.

    `records.jsonl` is the source of truth because appending one line is
    atomic enough at this scale to survive a crash mid-run. `records.json` is
    a derived view rebuilt from it, so the two cannot drift.
    """
    for record in records:
        _append_jsonl(settings.records_jsonl, record)
        if record.escalation.escalated:
            _append_jsonl(settings.escalation_jsonl, record)
    rebuild_records_json(settings)


def emit_records(records: list[TriageRecord], settings: Settings) -> list[Delivery]:
    """The full output stage: persist first, then notify the owning queues.

    Order matters. The JSONL sinks are durable and the webhooks are not, so the
    record exists on disk before anything leaves the process; a receiver that
    never answers cannot cost us the record.
    """
    write_records(records, settings)
    return deliver_records(records, settings)


def rebuild_records_json(settings: Settings) -> None:
    if not settings.records_jsonl.exists():
        return
    rows = [
        json.loads(line)
        for line in settings.records_jsonl.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    settings.records_json.write_text(
        json.dumps(rows, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
