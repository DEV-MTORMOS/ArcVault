"""The webhook sink: hand each record to the team that owns the work.

This mirrors the JSONL sinks rather than inventing a second routing model. A
record is POSTed to the receiver for its `intended_queue`, and an escalated
record is *additionally* POSTed to the escalation receiver -- exactly the way
`write_records` puts it in both records.jsonl and escalation.jsonl. The
intended queue is used, not the final one, because "Human Escalation" is not a
team with an inbox; it is the escalation receiver, and the queue that would
have owned the work still wants to see it.

Delivery is best effort by design. The files under data/output are the system
of record, so a receiver that is down or unconfigured costs nothing but a line
in webhook_deliveries.jsonl saying so. Nothing here can fail a run.

urllib rather than a client library: one POST of a small JSON body does not
justify a dependency, and the retry shape is the same one llm.py already uses.
"""

from __future__ import annotations

import json
import random
import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from .config import PIPELINE_VERSION, Settings
from .models import TriageRecord, utc_now_iso

# The escalation receiver is a target like a queue is, but it is not a queue --
# it never appears in `Routing`, so it gets its own label in the log.
ESCALATION_TARGET = "Escalation"

USER_AGENT = f"arcvault-triage/{PIPELINE_VERSION}"

# 429 is retryable despite being a 4xx; every other 4xx means the request
# itself is wrong, and repeating it will not make it right.
_RETRYABLE_STATUSES = frozenset({429})


class WebhookTransportError(RuntimeError):
    """A delivery attempt failed in a way that may succeed if repeated."""

    def __init__(self, detail: str, *, retry_after: float | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        self.retry_after = retry_after


class WebhookRejected(RuntimeError):
    """The receiver refused the request. Repeating it is pointless."""

    def __init__(self, detail: str, *, status: int) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status = status


@dataclass(frozen=True)
class Delivery:
    """The outcome of one record going to one receiver."""

    record_id: str
    target: str  # a queue name, or ESCALATION_TARGET
    endpoint: str  # redacted; see `redact_endpoint`
    delivered: bool
    status: int | None = None
    attempts: int = 0
    detail: str | None = None

    def as_log_row(self) -> dict[str, Any]:
        return {
            "logged_at": utc_now_iso(),
            "record_id": self.record_id,
            "target": self.target,
            "endpoint": self.endpoint,
            "delivered": self.delivered,
            "status": self.status,
            "attempts": self.attempts,
            "detail": self.detail,
        }


def redact_endpoint(url: str | None) -> str:
    """Host plus a short hint of the path.

    A webhook URL is a bearer credential -- the path *is* the secret. The log
    needs to identify which receiver was used, not to be enough to post to it.
    """
    if not url:
        return "unconfigured"
    parsed = urlsplit(url)
    tail = parsed.path.rsplit("/", 1)[-1]
    hint = f"/{tail[:8]}…" if tail else ""
    return f"{parsed.scheme}://{parsed.netloc}{hint}"


def build_payload(record: TriageRecord, target: str) -> dict[str, Any]:
    """Wrap the record so the receiver can tell why it got this delivery.

    The same record arrives at two receivers when it escalates; without the
    envelope, the escalation receiver could not distinguish its copy from a
    routine hand-off of the same work.
    """
    escalation = target == ESCALATION_TARGET
    return {
        "event": "triage.escalated" if escalation else "triage.routed",
        "target": target,
        "sent_at": utc_now_iso(),
        "pipeline_version": record.pipeline_version,
        "priority": record.classification.priority,
        "escalated": record.escalation.escalated,
        "record": record.model_dump(mode="json"),
    }


# --------------------------------------------------------------------------
# transport
# --------------------------------------------------------------------------
def _post(url: str, payload: dict[str, Any], *, timeout: float) -> int:
    """POST the payload once. Raises for anything that is not a 2xx."""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "X-ArcVault-Event": payload["event"],
            "X-ArcVault-Target": payload["target"],
            "X-ArcVault-Record-Id": payload["record"]["record_id"],
        },
    )
    try:
        with urlopen(request, timeout=timeout) as response:  # noqa: S310 - env-supplied
            return int(response.status)
    except HTTPError as exc:
        status = int(exc.code)
        if status >= 500 or status in _RETRYABLE_STATUSES:
            raise WebhookTransportError(
                f"receiver returned {status}", retry_after=_retry_after_seconds(exc)
            ) from exc
        raise WebhookRejected(f"receiver returned {status}", status=status) from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise WebhookTransportError(f"transport error: {exc}") from exc


PostFn = Callable[..., int]


def _retry_after_seconds(exc: HTTPError) -> float | None:
    raw = (exc.headers or {}).get("Retry-After")
    try:
        return float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _backoff(attempt: int) -> float:
    """~0.5s, 1s, 2s with jitter -- shorter than the LLM's, the hop is local."""
    base = 0.5 * 2 ** (attempt - 1)
    return base + random.uniform(0.0, 0.3 * base)


def _sleep(seconds: float) -> None:  # seam for tests
    time.sleep(seconds)


# --------------------------------------------------------------------------
# delivery
# --------------------------------------------------------------------------
def deliver_one(
    record: TriageRecord,
    target: str,
    url: str | None,
    settings: Settings,
    *,
    post: PostFn | None = None,
) -> Delivery:
    """Send one record to one receiver, retrying only what is worth retrying."""
    post = post or _post  # resolved late so the transport stays patchable
    endpoint = redact_endpoint(url)
    if url is None:
        return Delivery(
            record_id=record.record_id,
            target=target,
            endpoint=endpoint,
            delivered=False,
            detail=f"No webhook configured for {target}; record kept in the JSONL sinks only.",
        )

    payload = build_payload(record, target)
    attempts = max(settings.webhook_max_attempts, 1)
    last_detail = "unknown error"

    for attempt in range(1, attempts + 1):
        try:
            status = post(url, payload, timeout=settings.webhook_timeout)
        except WebhookRejected as exc:
            return Delivery(
                record_id=record.record_id,
                target=target,
                endpoint=endpoint,
                delivered=False,
                status=exc.status,
                attempts=attempt,
                detail=exc.detail,
            )
        except WebhookTransportError as exc:
            last_detail = exc.detail
            if attempt < attempts:
                _sleep(exc.retry_after or _backoff(attempt))
            continue

        return Delivery(
            record_id=record.record_id,
            target=target,
            endpoint=endpoint,
            delivered=True,
            status=status,
            attempts=attempt,
        )

    return Delivery(
        record_id=record.record_id,
        target=target,
        endpoint=endpoint,
        delivered=False,
        attempts=attempts,
        detail=f"Undelivered after {attempts} attempts. Last error: {last_detail}",
    )


def targets_for(record: TriageRecord, settings: Settings) -> list[tuple[str, str | None]]:
    """The receivers this record is owed, as (target, url) pairs."""
    pairs: list[tuple[str, str | None]] = []

    queue = record.routing.intended_queue
    if queue != "Human Escalation":
        pairs.append((queue, settings.webhook_urls.get(queue)))

    if record.escalation.escalated:
        pairs.append((ESCALATION_TARGET, settings.escalation_webhook))

    return pairs


def deliver_records(
    records: list[TriageRecord], settings: Settings, *, post: PostFn | None = None
) -> list[Delivery]:
    """Fan every record out to its receivers and log every attempt.

    Returns one `Delivery` per (record, receiver) pair, including the ones that
    were skipped for want of a configured URL, so a caller can report on the
    run without re-reading the log.
    """
    if not settings.webhooks_configured:
        return []

    deliveries = [
        deliver_one(record, target, url, settings, post=post)
        for record in records
        for target, url in targets_for(record, settings)
    ]
    _log(deliveries, settings)
    return deliveries


def _log(deliveries: list[Delivery], settings: Settings) -> None:
    if not deliveries:
        return
    settings.webhook_log.parent.mkdir(parents=True, exist_ok=True)
    with settings.webhook_log.open("a", encoding="utf-8") as handle:
        for delivery in deliveries:
            handle.write(json.dumps(delivery.as_log_row(), ensure_ascii=False) + "\n")
