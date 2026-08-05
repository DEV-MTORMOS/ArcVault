"""Shared builders for LLMAnalysis objects and a hermetic Settings."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from arcvault.config import Settings
from arcvault.models import LLMAnalysis


def make_analysis(**overrides: Any) -> LLMAnalysis:
    """A valid, middling analysis object; override only what a test is about."""
    payload: dict[str, Any] = {
        "category": "Bug Report",
        "priority_signal": "Medium",
        "confidence": 0.92,
        "category_rationale": "Reports defective behaviour rather than asking a question.",
        "core_issue": "User cannot complete an action.",
        "entities": [],
        "urgency": {
            "level": "Medium",
            "blast_radius": "single_user",
            "business_impact": "One user is blocked.",
            "time_sensitivity": "ongoing",
            "evidence": [],
        },
        "monetary": {
            "disputed_amount": None,
            "expected_amount": None,
            "charged_amount": None,
            "currency": None,
        },
        "summary": "A user is blocked by a defect.",
        "secondary_category": None,
    }
    urgency = overrides.pop("urgency", None)
    monetary = overrides.pop("monetary", None)
    if urgency:
        payload["urgency"].update(urgency)
    if monetary:
        payload["monetary"].update(monetary)
    payload.update(overrides)
    return LLMAnalysis.model_validate(payload)


def make_settings(data_dir: Path, **overrides: Any) -> Settings:
    """Settings built from literals, never from the environment.

    `Settings.load` reads .env, which would let the developer's real webhook
    endpoints leak into a test run. Tests that need a receiver pass their own.
    """
    payload: dict[str, Any] = {
        "data_dir": Path(data_dir),
        "samples_dir": Path(data_dir) / "samples",
        "fixtures_dir": Path(data_dir) / "fixtures",
        "api_key": None,
        "model": "test-model",
        "temperature": 0.0,
        "max_attempts": 3,
        "request_timeout": 60.0,
        "confidence_threshold": 0.70,
        "billing_escalation_usd": 500.0,
        "settle_poll_seconds": 0.0,
        "settle_stable_polls": 1,
        "webhook_urls": {},
        "escalation_webhook": None,
        "webhook_max_attempts": 3,
        "webhook_timeout": 5.0,
    }
    payload.update(overrides)
    return Settings(**payload)


class Recorder:
    """A stand-in webhook receiver: records calls, replays scripted outcomes.

    An `int` outcome is returned as a status code, an `Exception` is raised.
    The last outcome repeats, so `Recorder(200)` answers every call.
    """

    def __init__(self, *outcomes: object) -> None:
        self.outcomes = list(outcomes) or [200]
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, url: str, payload: dict, *, timeout: float) -> int:
        self.calls.append((url, payload))
        outcome = self.outcomes[min(len(self.calls) - 1, len(self.outcomes) - 1)]
        if isinstance(outcome, Exception):
            raise outcome
        return int(outcome)


@pytest.fixture
def analysis_factory():
    return make_analysis


@pytest.fixture
def settings_factory(tmp_path):
    def build(**overrides: Any) -> Settings:
        return make_settings(tmp_path, **overrides)

    return build
