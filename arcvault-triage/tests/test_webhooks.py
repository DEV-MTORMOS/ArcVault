"""Webhook sink tests: who gets a record, and what happens when a receiver misbehaves.

No network. The transport is injected, so every branch -- retryable, rejected,
unconfigured -- is exercised without a live endpoint.
"""

from __future__ import annotations

import json

import pytest

from arcvault import webhooks
from arcvault.config import QUEUE_WEBHOOK_ENV, Settings
from arcvault.models import InboundMessage
from arcvault.pipeline import build_record
from arcvault.webhooks import (
    ESCALATION_TARGET,
    WebhookRejected,
    WebhookTransportError,
    deliver_one,
    deliver_records,
    redact_endpoint,
    targets_for,
)

from .conftest import Recorder, make_analysis, make_settings

ENG = "https://webhook.example/eng-2f8a1c7d"
BILL = "https://webhook.example/bill-9c4e2b11"
ESC = "https://webhook.example/esc-5d7f0a33"


def make_record(settings: Settings, *, body: str = "I get a 403 on login.", **overrides):
    """A record built through the real rules layer, not hand-assembled."""
    analysis = make_analysis(**overrides)
    return build_record(
        InboundMessage(id="msg-001", source="Email", body=body),
        analysis,
        settings,
        source_file="msg-001.json",
        attempts=1,
        latency_ms=12,
        warnings=[],
    )


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """Backoff is asserted on separately; tests should not wait for it."""
    monkeypatch.setattr(webhooks, "_sleep", lambda seconds: None)


# --------------------------------------------------------------------------
# fan-out: which receivers a record is owed
# --------------------------------------------------------------------------
def test_every_queue_in_the_routing_table_has_an_env_var():
    """A new queue must not silently lose its webhook."""
    from arcvault.models import Queue

    routable = set(Queue.__args__) - {"Human Escalation"}
    assert routable == set(QUEUE_WEBHOOK_ENV)


def test_clean_record_goes_only_to_its_queue(tmp_path):
    settings = make_settings(tmp_path, webhook_urls={"Engineering": ENG}, escalation_webhook=ESC)
    record = make_record(settings)  # Bug Report, single user, 0.92 confidence

    assert record.escalation.escalated is False
    assert targets_for(record, settings) == [("Engineering", ENG)]


def test_escalated_record_also_goes_to_the_escalation_receiver(tmp_path):
    settings = make_settings(tmp_path, webhook_urls={"Engineering": ENG}, escalation_webhook=ESC)
    record = make_record(settings, urgency={"blast_radius": "multiple_users"})

    assert record.escalation.escalated is True
    assert targets_for(record, settings) == [("Engineering", ENG), (ESCALATION_TARGET, ESC)]


def test_unclassifiable_record_goes_to_escalation_only(tmp_path):
    """`intended_queue` is Human Escalation, which is not a team inbox."""
    settings = make_settings(tmp_path, webhook_urls={"Engineering": ENG}, escalation_webhook=ESC)
    record = build_record(
        InboundMessage(id="msg-009", body="unreadable"),
        None,
        settings,
        source_file="msg-009.json",
        attempts=3,
        latency_ms=5,
        warnings=[],
        pipeline_error="no valid analysis",
    )

    assert record.routing.intended_queue == "Human Escalation"
    assert targets_for(record, settings) == [(ESCALATION_TARGET, ESC)]


def test_billing_record_uses_the_billing_receiver(tmp_path):
    settings = make_settings(tmp_path, webhook_urls={"Engineering": ENG, "Billing": BILL})
    record = make_record(
        settings,
        body="Invoice INV-1 is wrong.",
        category="Billing Issue",
        monetary={"charged_amount": 1240.0, "expected_amount": 980.0},
    )

    assert targets_for(record, settings) == [("Billing", BILL)]


# --------------------------------------------------------------------------
# payload
# --------------------------------------------------------------------------
def test_payload_carries_the_record_and_names_the_event(tmp_path):
    settings = make_settings(tmp_path, webhook_urls={"Engineering": ENG}, escalation_webhook=ESC)
    record = make_record(settings, urgency={"blast_radius": "all_users"})
    post = Recorder(200, 200)

    deliver_records([record], settings, post=post)

    (queue_url, queue_payload), (esc_url, esc_payload) = post.calls
    assert (queue_url, esc_url) == (ENG, ESC)
    assert queue_payload["event"] == "triage.routed"
    assert esc_payload["event"] == "triage.escalated"
    # The same record, addressed twice -- the envelope is what differs.
    assert queue_payload["record"] == esc_payload["record"]
    assert queue_payload["record"]["record_id"] == "msg-001"
    assert queue_payload["record"]["classification"]["priority"] == "High"
    # Serialisable as-is: the transport json.dumps must not be able to fail.
    json.dumps(queue_payload)


# --------------------------------------------------------------------------
# failure handling
# --------------------------------------------------------------------------
def test_retries_a_transport_error_then_succeeds(tmp_path):
    settings = make_settings(tmp_path, webhook_urls={"Engineering": ENG})
    record = make_record(settings)
    post = Recorder(WebhookTransportError("receiver returned 503"), 202)

    delivery, = deliver_records([record], settings, post=post)

    assert (delivery.delivered, delivery.status, delivery.attempts) == (True, 202, 2)


def test_gives_up_after_max_attempts(tmp_path):
    settings = make_settings(
        tmp_path, webhook_urls={"Engineering": ENG}, webhook_max_attempts=2
    )
    record = make_record(settings)
    post = Recorder(WebhookTransportError("transport error: timed out"))

    delivery, = deliver_records([record], settings, post=post)

    assert delivery.delivered is False
    assert delivery.attempts == 2
    assert len(post.calls) == 2
    assert "timed out" in delivery.detail


def test_does_not_retry_a_rejection(tmp_path):
    settings = make_settings(tmp_path, webhook_urls={"Engineering": ENG})
    record = make_record(settings)
    post = Recorder(WebhookRejected("receiver returned 404", status=404))

    delivery, = deliver_records([record], settings, post=post)

    assert (delivery.delivered, delivery.status) == (False, 404)
    assert len(post.calls) == 1


def test_unconfigured_queue_is_a_logged_skip_not_a_failure(tmp_path):
    """.env has no WEBHOOK_SUPPORT; a Support record must still be accounted for."""
    settings = make_settings(tmp_path, escalation_webhook=ESC)
    record = make_record(
        settings,
        body="How do I change the date format on a report?",
        category="Technical Question",
    )
    post = Recorder(200)

    delivery, = deliver_records([record], settings, post=post)

    assert record.routing.intended_queue == "Support"
    assert (delivery.delivered, delivery.attempts) == (False, 0)
    assert delivery.endpoint == "unconfigured"
    assert "No webhook configured for Support" in delivery.detail
    assert post.calls == []


def test_no_receivers_configured_means_no_log_and_no_calls(tmp_path):
    settings = make_settings(tmp_path)
    post = Recorder(200)

    assert deliver_records([make_record(settings)], settings, post=post) == []
    assert post.calls == []
    assert not settings.webhook_log.exists()


# --------------------------------------------------------------------------
# the log
# --------------------------------------------------------------------------
def test_every_attempt_is_logged_with_a_redacted_endpoint(tmp_path):
    settings = make_settings(tmp_path, webhook_urls={"Engineering": ENG}, escalation_webhook=ESC)
    record = make_record(settings, urgency={"blast_radius": "multiple_users"})

    post = Recorder(200, WebhookRejected("receiver returned 410", status=410))
    deliver_records([record], settings, post=post)

    rows = [
        json.loads(line)
        for line in settings.webhook_log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    # A receiver that is gone is recorded next to the one that answered; the
    # log is the only place a half-delivered escalation shows up.
    assert [(row["target"], row["delivered"], row["status"]) for row in rows] == [
        ("Engineering", True, 200),
        (ESCALATION_TARGET, False, 410),
    ]
    assert all(row["record_id"] == "msg-001" for row in rows)
    # The secret path must not reach the log.
    assert "eng-2f8a1c7d" not in settings.webhook_log.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://webhook.site/0f52a677-64ed-4d37-a1a6-8222556e69d8", "https://webhook.site/0f52a677…"),
        ("https://hooks.example.com/", "https://hooks.example.com"),
        (None, "unconfigured"),
    ],
)
def test_redaction_keeps_the_host_and_drops_the_credential(url, expected):
    assert redact_endpoint(url) == expected


# --------------------------------------------------------------------------
# a single delivery, directly
# --------------------------------------------------------------------------
def test_deliver_one_reports_the_target_it_was_given(tmp_path):
    settings = make_settings(tmp_path)
    record = make_record(settings)

    delivery = deliver_one(record, "Engineering", ENG, settings, post=Recorder(204))

    assert (delivery.target, delivery.status, delivery.delivered) == ("Engineering", 204, True)
