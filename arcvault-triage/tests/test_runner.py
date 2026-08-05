"""Runner tests: the inbox state machine, end to end.

These run the real pipeline -- `process_file`, the rules layer, `emit_records`
-- against recorded fixtures in a tmp_path, so a message genuinely travels from
inbox to backup without a network call or an API key. Only the webhook
transport is stubbed, and only in the tests that configure a receiver.
"""

from __future__ import annotations

import json

import pytest

from arcvault import webhooks
from arcvault.llm import fixture_key
from arcvault.runner import (
    drain_inbox,
    file_digest,
    has_settled,
    load_index,
    process_one,
    recover_stale,
)

from .conftest import Recorder, make_analysis, make_settings

BUG_BODY = "I get a 403 on login and cannot get any work done."
OUTAGE_BODY = "Our dashboard stopped loading. Multiple users affected on our side."

ENG = "https://webhook.example/eng-2f8a1c7d"
ESC = "https://webhook.example/esc-5d7f0a33"


@pytest.fixture
def settings(tmp_path):
    """A hermetic pipeline: tmp data dir, no receivers, no credentials."""
    built = make_settings(tmp_path / "data", fixtures_dir=tmp_path / "fixtures")
    built.ensure_dirs()
    return built


def record_fixture(settings, body: str, **overrides) -> None:
    """Stand in for the deferred `record-fixtures` command."""
    analysis = make_analysis(**overrides)
    path = settings.fixtures_dir / f"{fixture_key(body)}.json"
    path.write_text(
        json.dumps({"response": analysis.model_dump(mode="json")}), encoding="utf-8"
    )


def drop(settings, name: str, body: str = BUG_BODY, *, encoding: str = "utf-8", **fields):
    """Write a message into the inbox the way an operator would."""
    payload = {"id": name.removesuffix(".json"), "source": "Email", "body": body}
    payload.update(fields)
    path = settings.inbox / name
    path.write_text(json.dumps(payload), encoding=encoding)
    return path


def read_jsonl(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# --------------------------------------------------------------------------
# the happy path
# --------------------------------------------------------------------------
def test_a_message_moves_inbox_to_backup_and_produces_a_record(settings):
    record_fixture(settings, BUG_BODY)
    drop(settings, "msg-001.json")

    summary = drain_inbox(settings, offline=True)

    result, = summary.results
    assert result.status == "processed"
    assert result.destination == settings.backup / "msg-001.json"
    assert not (settings.inbox / "msg-001.json").exists()
    assert list(settings.processing.iterdir()) == []

    row, = read_jsonl(settings.records_jsonl)
    assert row["record_id"] == "msg-001"
    assert row["source_file"] == "msg-001.json"  # the inbox name, not processing/
    assert row["routing"]["intended_queue"] == "Engineering"


def test_escalated_message_also_reaches_the_escalation_sink(settings):
    record_fixture(
        settings,
        OUTAGE_BODY,
        category="Incident/Outage",
        urgency={"blast_radius": "multiple_users"},
    )
    drop(settings, "msg-005.json", OUTAGE_BODY)

    drain_inbox(settings, offline=True)

    escalated, = read_jsonl(settings.escalation_jsonl)
    assert escalated["record_id"] == "msg-005"
    assert {reason["code"] for reason in escalated["escalation"]["reasons"]} == {"E2", "E3"}


def test_a_file_dropped_with_a_bom_still_parses(settings):
    """PowerShell's `Out-File` and `>` write UTF-8 with a BOM."""
    record_fixture(settings, BUG_BODY)
    drop(settings, "bom.json", encoding="utf-8-sig")

    summary = drain_inbox(settings, offline=True)

    assert [result.status for result in summary.results] == ["processed"]
    assert read_jsonl(settings.records_jsonl)[0]["record_id"] == "bom"


# --------------------------------------------------------------------------
# failure
# --------------------------------------------------------------------------
def test_unparseable_file_lands_in_failed_with_a_sidecar(settings):
    path = settings.inbox / "broken.json"
    path.write_text("{not json", encoding="utf-8")

    summary = drain_inbox(settings, offline=True)

    result, = summary.results
    assert result.status == "failed"
    assert summary.failed is True
    assert result.destination == settings.failed / "broken.json"

    sidecar = settings.failed / "broken.json.error.txt"
    lines = sidecar.read_text(encoding="utf-8").splitlines()
    assert lines[1] == "source: broken.json"
    assert "Could not read JSON" in lines[2]


def test_an_unanalysable_message_fails_but_still_produces_a_record(settings):
    """No fixture: the LLM step fails, which is an E6 escalation, not a drop."""
    drop(settings, "msg-009.json", "a message nobody recorded a fixture for")

    summary = drain_inbox(settings, offline=True)

    result, = summary.results
    assert result.status == "failed"
    assert (settings.failed / "msg-009.json.error.txt").exists()

    row, = read_jsonl(settings.records_jsonl)
    assert row["classification"]["category"] == "Unclassified"
    assert [reason["code"] for reason in row["escalation"]["reasons"]] == ["E6"]
    assert row["raw_message"] == "a message nobody recorded a fixture for"


def test_a_second_file_of_the_same_name_does_not_overwrite_the_first(settings):
    record_fixture(settings, BUG_BODY)
    drop(settings, "msg-001.json")
    drain_inbox(settings, offline=True)

    drop(settings, "msg-001.json", BUG_BODY, id="msg-001-again")
    drain_inbox(settings, offline=True)

    assert sorted(path.name for path in settings.backup.iterdir()) == [
        "msg-001-1.json",
        "msg-001.json",
    ]


# --------------------------------------------------------------------------
# the processed index
# --------------------------------------------------------------------------
def test_redropping_an_identical_file_is_skipped(settings):
    record_fixture(settings, BUG_BODY)
    drop(settings, "msg-001.json")
    drain_inbox(settings, offline=True)

    drop(settings, "msg-001.json")
    summary = drain_inbox(settings, offline=True)

    assert [result.status for result in summary.results] == ["skipped"]
    assert len(read_jsonl(settings.records_jsonl)) == 1  # not duplicated
    assert (settings.inbox / "msg-001.json").exists()  # left where it was


def test_force_reprocesses_a_file_the_index_has_seen(settings):
    record_fixture(settings, BUG_BODY)
    drop(settings, "msg-001.json")
    drain_inbox(settings, offline=True)

    drop(settings, "msg-001.json")
    summary = drain_inbox(settings, offline=True, force=True)

    assert [result.status for result in summary.results] == ["processed"]
    assert len(read_jsonl(settings.records_jsonl)) == 2


def test_an_edited_file_of_the_same_name_is_new_work(settings):
    """The index is keyed by content, so a correction is not mistaken for a repeat."""
    record_fixture(settings, BUG_BODY)
    record_fixture(settings, OUTAGE_BODY, category="Incident/Outage")
    drop(settings, "msg-001.json")
    drain_inbox(settings, offline=True)

    drop(settings, "msg-001.json", OUTAGE_BODY)
    summary = drain_inbox(settings, offline=True)

    assert [result.status for result in summary.results] == ["processed"]
    assert len(load_index(settings)) == 2


def test_the_index_survives_being_corrupt(settings):
    record_fixture(settings, BUG_BODY)
    settings.processed_index.write_text("{ truncated", encoding="utf-8")
    drop(settings, "msg-001.json")

    summary = drain_inbox(settings, offline=True)

    assert [result.status for result in summary.results] == ["processed"]
    assert len(load_index(settings)) == 1


def test_file_digest_tracks_content_not_name(settings):
    first = drop(settings, "a.json", id="msg-1")
    second = drop(settings, "b.json", id="msg-1")
    assert file_digest(first) == file_digest(second)

    third = drop(settings, "c.json", OUTAGE_BODY, id="msg-1")
    assert file_digest(third) != file_digest(first)


# --------------------------------------------------------------------------
# crash recovery and settling
# --------------------------------------------------------------------------
def test_a_file_abandoned_in_processing_is_returned_to_the_inbox(settings):
    record_fixture(settings, BUG_BODY)
    stranded = settings.processing / "msg-001.json"
    stranded.write_text(json.dumps({"id": "msg-001", "body": BUG_BODY}), encoding="utf-8")

    notes: list[str] = []
    summary = drain_inbox(settings, offline=True, report=notes.append)

    assert [result.status for result in summary.results] == ["processed"]
    assert list(settings.processing.iterdir()) == []
    assert (settings.backup / "msg-001.json").exists()
    assert any("interrupted" in note for note in notes)


def test_recover_stale_is_a_no_op_when_processing_is_empty(settings):
    assert recover_stale(settings) == []


def test_a_file_that_keeps_growing_is_left_for_the_next_pass(settings, monkeypatch):
    from arcvault import runner

    path = drop(settings, "slow.json")
    settled = make_settings(
        settings.data_dir, fixtures_dir=settings.fixtures_dir, settle_stable_polls=2
    )
    monkeypatch.setattr(
        runner, "_sleep", lambda seconds: path.write_text(path.read_text() + " ")
    )

    assert has_settled(path, settled) is False


def test_a_still_file_settles(settings):
    path = drop(settings, "quiet.json")
    assert has_settled(path, settings) is True


# --------------------------------------------------------------------------
# the webhook hand-off
# --------------------------------------------------------------------------
def test_a_processed_record_is_posted_to_its_queue_receiver(settings, monkeypatch):
    wired = make_settings(
        settings.data_dir,
        fixtures_dir=settings.fixtures_dir,
        webhook_urls={"Engineering": ENG},
        escalation_webhook=ESC,
    )
    post = Recorder(200)
    monkeypatch.setattr(webhooks, "_post", post)

    record_fixture(settings, BUG_BODY)
    drop(settings, "msg-001.json")

    summary = drain_inbox(wired, offline=True)

    delivery, = summary.deliveries
    assert (delivery.target, delivery.delivered) == ("Engineering", True)
    (url, payload), = post.calls
    assert url == ENG
    assert payload["record"]["record_id"] == "msg-001"


def test_no_receivers_configured_means_no_delivery_attempt(settings):
    record_fixture(settings, BUG_BODY)
    drop(settings, "msg-001.json")

    summary = drain_inbox(settings, offline=True)

    assert summary.deliveries == []
    assert not settings.webhook_log.exists()


# --------------------------------------------------------------------------
# ordering
# --------------------------------------------------------------------------
def test_the_inbox_is_drained_in_name_order(settings):
    record_fixture(settings, BUG_BODY)
    for name in ("msg-003.json", "msg-001.json", "msg-002.json"):
        drop(settings, name)

    summary = drain_inbox(settings, offline=True)

    assert [result.source.name for result in summary.results] == [
        "msg-001.json",
        "msg-002.json",
        "msg-003.json",
    ]


def test_process_one_reports_a_skip_without_touching_the_file(settings):
    record_fixture(settings, BUG_BODY)
    path = drop(settings, "msg-001.json")
    process_one(path, settings, offline=True)

    again = drop(settings, "msg-001.json")
    result = process_one(again, settings, offline=True)

    assert result.status == "skipped"
    assert again.exists()
