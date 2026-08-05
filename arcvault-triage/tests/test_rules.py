"""Rules-layer tests: routing, escalation boundaries, and the priority floor.

No API key, no filesystem, no network -- `rules.py` is pure, which is the
point of keeping the decision layer out of the prompt.
"""

from __future__ import annotations

import pytest

from arcvault.rules import (
    apply_rules,
    billing_discrepancy,
    derive_priority,
    evaluate_escalations,
    route,
)

from .conftest import make_analysis

SAMPLE_5_BODY = (
    "Our main dashboard stopped loading about twenty minutes ago. It just "
    "spins and then shows a blank page. Multiple users affected on our side."
)


def codes(reasons) -> set[str]:
    return {reason.code for reason in reasons}


# --------------------------------------------------------------------------
# §7.2 routing -- one case per rule ID
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("category", "body", "expected_queue", "expected_rule"),
    [
        ("Incident/Outage", "the service is unavailable", "Engineering", "R-ENG-01"),
        ("Bug Report", "I get a 403 on login", "Engineering", "R-ENG-02"),
        ("Feature Request", "please add a CSV export", "Product", "R-PROD-01"),
        ("Billing Issue", "our invoice is wrong", "Billing", "R-BILL-01"),
        (
            "Technical Question",
            "Does ArcVault support SAML with Okta?",
            "IT/Security",
            "R-SEC-01",
        ),
        (
            "Technical Question",
            "How do I change the date format on a report?",
            "Support",
            "R-SUP-01",
        ),
    ],
)
def test_routing_table(category, body, expected_queue, expected_rule):
    outcome = route(make_analysis(category=category), body)
    assert (outcome.intended_queue, outcome.routing_rule_id) == (
        expected_queue,
        expected_rule,
    )


def test_r_sec_01_matches_whole_words_only():
    """`sso` must not fire inside `session`, or every message routes to Security."""
    outcome = route(
        make_analysis(category="Technical Question"),
        "My session keeps expiring and the assortment view is slow.",
    )
    assert outcome.routing_rule_id == "R-SUP-01"


def test_route_without_analysis_falls_back():
    outcome = route(None, "anything")
    assert (outcome.intended_queue, outcome.routing_rule_id) == (
        "Human Escalation",
        "R-FALLBACK",
    )


def test_fallback_preserves_intended_queue():
    """R-FALLBACK supersedes the category rule but must not erase its choice."""
    outcome = apply_rules(
        make_analysis(category="Billing Issue", confidence=0.42), "invoice looks wrong"
    )
    assert outcome.routing_rule_id == "R-FALLBACK"
    assert outcome.intended_queue == "Billing"
    assert outcome.final_queue == "Human Escalation"
    assert any("superseded R-BILL-01" in warning for warning in outcome.warnings)


# --------------------------------------------------------------------------
# §7.3 escalation
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("confidence", "should_escalate"),
    [(0.69, True), (0.70, False), (0.71, False)],
)
def test_e1_confidence_boundary(confidence, should_escalate):
    reasons = evaluate_escalations(
        make_analysis(confidence=confidence), "a plain question"
    )
    assert ("E1" in codes(reasons)) is should_escalate


@pytest.mark.parametrize(
    ("blast_radius", "should_escalate"),
    [
        ("single_user", False),
        ("multiple_users", True),
        ("all_users", True),
        ("unknown", False),
    ],
)
def test_e2_blast_radius(blast_radius, should_escalate):
    reasons = evaluate_escalations(
        make_analysis(urgency={"blast_radius": blast_radius}), "something is broken"
    )
    assert ("E2" in codes(reasons)) is should_escalate


def test_e3_fires_on_sample_5_wording_without_the_word_outage():
    """Sample 5 never says "outage" -- E2 and E3 must both still catch it."""
    assert "outage" not in SAMPLE_5_BODY.lower()
    reasons = evaluate_escalations(
        make_analysis(
            category="Incident/Outage",
            priority_signal="High",
            urgency={"blast_radius": "multiple_users", "level": "High"},
        ),
        SAMPLE_5_BODY,
    )
    assert {"E2", "E3"} <= codes(reasons)


def test_e3_is_independent_of_the_models_blast_radius():
    """The safety net exists for when the model under-reads blast radius."""
    reasons = evaluate_escalations(
        make_analysis(urgency={"blast_radius": "single_user"}), SAMPLE_5_BODY
    )
    assert codes(reasons) == {"E3"}


@pytest.mark.parametrize(
    ("charged", "expected", "should_escalate"),
    [
        (1479.0, 980.0, False),  # $499 discrepancy
        (1480.0, 980.0, False),  # $500 exactly -- rule is strictly greater than
        (1481.0, 980.0, True),  # $501
        (1240.0, 980.0, False),  # sample 3: $260
    ],
)
def test_e4_boundary_uses_the_discrepancy_not_the_total(
    charged, expected, should_escalate
):
    reasons = evaluate_escalations(
        make_analysis(
            category="Billing Issue",
            monetary={
                "charged_amount": charged,
                "expected_amount": expected,
                "currency": "USD",
            },
        ),
        "our invoice is wrong",
    )
    assert ("E4" in codes(reasons)) is should_escalate


def test_e4_falls_back_to_disputed_amount_when_only_one_figure_is_present():
    analysis = make_analysis(
        category="Billing Issue", monetary={"disputed_amount": 750.0}
    )
    assert billing_discrepancy(analysis) == 750.0
    assert "E4" in codes(evaluate_escalations(analysis, "we were overcharged"))


def test_e4_ignores_a_large_invoice_with_a_small_error():
    """Sample 3's shape: a $1,240 invoice is not itself an escalation."""
    analysis = make_analysis(
        category="Billing Issue",
        monetary={"charged_amount": 1240.0, "expected_amount": 980.0},
    )
    assert billing_discrepancy(analysis) == 260.0
    assert not evaluate_escalations(analysis, "invoice INV-2026-0417 is wrong")


def test_e5_security_signal():
    reasons = evaluate_escalations(
        make_analysis(), "we think an account was compromised and data leak is possible"
    )
    assert "E5" in codes(reasons)


def test_e6_pipeline_failure_yields_a_record_not_an_exception():
    outcome = apply_rules(None, "unparseable", pipeline_error="schema invalid x3")
    assert outcome.escalated is True
    assert codes(outcome.reasons) == {"E6"}
    assert outcome.final_queue == "Human Escalation"
    assert outcome.priority == "High"


def test_a_record_can_escalate_for_several_reasons_at_once():
    reasons = evaluate_escalations(
        make_analysis(
            category="Incident/Outage",
            confidence=0.55,
            urgency={"blast_radius": "all_users"},
        ),
        "total outage, credentials exposed",
    )
    assert codes(reasons) == {"E1", "E2", "E3", "E5"}
    assert [reason.code for reason in reasons] == sorted(codes(reasons))


# --------------------------------------------------------------------------
# §7.1 priority
# --------------------------------------------------------------------------
def test_rule_floor_overrides_a_too_low_model_signal():
    outcome = apply_rules(
        make_analysis(
            category="Incident/Outage",
            priority_signal="Low",
            urgency={"blast_radius": "all_users"},
        ),
        "everything is down",
    )
    assert outcome.priority == "High"
    assert any("Priority raised" in warning for warning in outcome.warnings)


def test_model_signal_wins_when_it_is_higher_than_the_floor():
    outcome = derive_priority(
        make_analysis(category="Feature Request", priority_signal="High"),
        "please add bulk export",
    )
    assert (outcome.priority, outcome.floor) == ("High", "Low")


@pytest.mark.parametrize(
    ("kwargs", "body", "expected_floor"),
    [
        ({"category": "Feature Request"}, "add a CSV export please", "Low"),
        ({"category": "Bug Report"}, "I get a 403 on login", "Medium"),
        (
            {
                "category": "Billing Issue",
                "monetary": {"charged_amount": 1240.0, "expected_amount": 980.0},
            },
            "invoice is wrong",
            "Medium",
        ),
        (
            {
                "category": "Billing Issue",
                "monetary": {"charged_amount": 2000.0, "expected_amount": 980.0},
            },
            "invoice is very wrong",
            "High",
        ),
        (
            {"category": "Technical Question", "urgency": {"time_sensitivity": "ongoing"}},
            "does ArcVault support Okta SSO? we decide this quarter",
            "Medium",
        ),
        (
            {"category": "Technical Question", "urgency": {"time_sensitivity": "none"}},
            "just curious how reports are ordered",
            "Low",
        ),
    ],
)
def test_priority_floors(kwargs, body, expected_floor):
    assert derive_priority(make_analysis(**kwargs), body).floor == expected_floor


def test_a_single_user_login_failure_is_not_a_core_function_loss():
    """The model's own words ("blocked ... entirely") must not inflate one user to High."""
    outcome = derive_priority(
        make_analysis(
            category="Bug Report",
            urgency={
                "blast_radius": "single_user",
                "business_impact": "Blocked from accessing the product entirely.",
            },
        ),
        "I keep getting a 403 error",
    )
    assert outcome.priority == "Medium"


def test_clean_record_does_not_escalate_and_keeps_its_queue():
    outcome = apply_rules(
        make_analysis(category="Feature Request", priority_signal="Low", confidence=0.95),
        "it would be useful to bulk export audit logs",
    )
    assert outcome.escalated is False
    assert (outcome.intended_queue, outcome.final_queue) == ("Product", "Product")
    assert outcome.routing_rule_id == "R-PROD-01"
