"""The deterministic decision layer.

The model classifies and extracts; this module decides. Nothing here calls out
to a network, reads a file, or holds state, so every routing and escalation
outcome is a pure function of (analysis, message body) and is unit-testable
without an API key. That split is the central design argument of the
submission -- see ARCHITECTURE.md, "the LLM/rules split".

Keyword nets appear several times below (R-SEC-01, E3, E5, the priority
floors). They are deliberately blunt second lines of defence for the case
where the model under-reads a signal. At production scale you replace them
with an evaluated classifier rather than growing the list; growing the list is
how a rules layer rots.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .models import LLMAnalysis, PriorityLevel

PRIORITY_ORDER: dict[str, int] = {"Low": 0, "Medium": 1, "High": 2}

# --------------------------------------------------------------------------
# keyword sets
# --------------------------------------------------------------------------
# R-SEC-01: a Technical Question about any of these belongs to IT/Security.
SECURITY_TOPIC_TERMS = (
    "sso",
    "saml",
    "okta",
    "oauth",
    "mfa",
    "2fa",
    "ldap",
    "scim",
    "auth provider",
    "permissions",
    "access control",
    "encryption",
    "soc 2",
    "gdpr",
    "audit log",
)

# E3: outage language, for when the model under-reads blast radius.
OUTAGE_PHRASES = (
    "outage",
    "down for all users",
    "service unavailable",
    "multiple users affected",
    "everyone is",
    "all our users",
    "nothing loads",
    "stopped loading",
    "can't access at all",
)

# E5: an active security event, not merely a security-adjacent topic.
SECURITY_INCIDENT_PHRASES = (
    "breach",
    "unauthorized access",
    "unauthorised access",
    "data leak",
    "credentials exposed",
    "compromised",
)

# Priority floor: total loss of a core function at the service level. Only
# consulted when the blast radius is wider than one user -- a single customer
# who cannot log in is "blocked or degraded" (Medium), not a loss of the
# function itself. See ARCHITECTURE.md, "Escalation logic".
CORE_FUNCTION_LOSS_PHRASES = (
    "nothing loads",
    "can't access at all",
    "cannot access at all",
    "completely unusable",
    "totally broken",
    "entirely unavailable",
    "service unavailable",
)


def _contains_term(haystack: str, term: str) -> bool:
    """Word-boundary match, so `sso` does not fire inside `session`."""
    return re.search(rf"(?<!\w){re.escape(term)}(?!\w)", haystack) is not None


def _matched(haystack: str, terms: tuple[str, ...]) -> list[str]:
    return [term for term in terms if _contains_term(haystack, term)]


def _searchable_text(analysis: LLMAnalysis | None, body: str) -> str:
    """Body plus the model's own extractions, lowercased.

    Including `core_issue` and entity values lets a keyword net catch a signal
    the customer phrased obliquely but the model restated plainly.
    """
    parts = [body or ""]
    if analysis is not None:
        parts.append(analysis.core_issue)
        parts.append(analysis.urgency.business_impact)
        parts.extend(analysis.urgency.evidence)
        parts.extend(entity.value for entity in analysis.entities)
    return re.sub(r"\s+", " ", " ".join(parts)).lower()


# --------------------------------------------------------------------------
# §7.4.1 monetary discrepancy
# --------------------------------------------------------------------------
def billing_discrepancy(analysis: LLMAnalysis | None) -> float | None:
    """The disputed *difference*, not the invoice total.

    A $1,240 charge against a $980 contract rate is a $260 discrepancy. The
    $500 threshold is meant to catch large errors, not large invoices --
    see ARCHITECTURE.md, "Routing logic".
    """
    if analysis is None:
        return None
    money = analysis.monetary
    if money.charged_amount is not None and money.expected_amount is not None:
        return abs(money.charged_amount - money.expected_amount)
    if money.disputed_amount is not None:
        return abs(money.disputed_amount)
    return None


# --------------------------------------------------------------------------
# §7.1 priority
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class PriorityOutcome:
    priority: PriorityLevel
    floor: PriorityLevel
    reason: str | None  # why the floor sits where it does, if above Low


def derive_priority(
    analysis: LLMAnalysis | None, body: str, *, billing_threshold: float = 500.0
) -> PriorityOutcome:
    """Final priority is the higher of the model's signal and a rule floor."""
    if analysis is None:
        return PriorityOutcome("High", "High", "pipeline failure requires review")

    text = _searchable_text(analysis, body)
    blast = analysis.urgency.blast_radius
    discrepancy = billing_discrepancy(analysis)

    # --- High floor ---------------------------------------------------
    if blast in {"multiple_users", "all_users"}:
        floor, reason = "High", f"blast_radius={blast}"
    elif _matched(text, SECURITY_INCIDENT_PHRASES):
        floor, reason = "High", "security incident language present"
    elif analysis.category == "Billing Issue" and (discrepancy or 0) > billing_threshold:
        floor, reason = "High", f"billing discrepancy ${discrepancy:,.2f}"
    elif analysis.category == "Incident/Outage":
        floor, reason = "High", "an outage is a complete loss of a core function"
    elif blast != "single_user" and _matched(text, CORE_FUNCTION_LOSS_PHRASES):
        floor, reason = "High", "complete loss of a core function"

    # --- Medium floor -------------------------------------------------
    elif analysis.category == "Billing Issue" and discrepancy is not None:
        floor, reason = "Medium", f"billing discrepancy ${discrepancy:,.2f}"
    elif blast == "single_user" and analysis.category in {
        "Bug Report",
        "Billing Issue",
        "Incident/Outage",
    }:
        floor, reason = "Medium", "a single user is blocked or degraded"
    elif analysis.category == "Technical Question" and (
        analysis.urgency.time_sensitivity in {"immediate", "ongoing"}
    ):
        floor, reason = "Medium", "time-bound evaluation question"

    # --- Low ----------------------------------------------------------
    else:
        floor, reason = "Low", None

    signal = analysis.priority_signal
    priority = signal if PRIORITY_ORDER[signal] >= PRIORITY_ORDER[floor] else floor
    return PriorityOutcome(priority, floor, reason)


# --------------------------------------------------------------------------
# §7.2 routing
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class RoutingOutcome:
    intended_queue: str
    routing_rule_id: str


def route(analysis: LLMAnalysis | None, body: str) -> RoutingOutcome:
    """Map category (plus subject matter, for Technical Question) to a queue.

    Returns the *intended* queue only. Escalation may later override the final
    queue, but the intended queue is always preserved on the record so a
    reviewer can see where the message was headed.
    """
    if analysis is None:
        return RoutingOutcome("Human Escalation", "R-FALLBACK")

    category = analysis.category
    if category == "Incident/Outage":
        return RoutingOutcome("Engineering", "R-ENG-01")
    if category == "Bug Report":
        return RoutingOutcome("Engineering", "R-ENG-02")
    if category == "Feature Request":
        return RoutingOutcome("Product", "R-PROD-01")
    if category == "Billing Issue":
        return RoutingOutcome("Billing", "R-BILL-01")

    # Technical Question splits on subject matter.
    if _matched(_searchable_text(analysis, body), SECURITY_TOPIC_TERMS):
        return RoutingOutcome("IT/Security", "R-SEC-01")
    return RoutingOutcome("Support", "R-SUP-01")


# --------------------------------------------------------------------------
# §7.3 escalation
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Reason:
    code: str
    detail: str


def evaluate_escalations(
    analysis: LLMAnalysis | None,
    body: str,
    *,
    confidence_threshold: float = 0.70,
    billing_threshold: float = 500.0,
    pipeline_error: str | None = None,
) -> list[Reason]:
    """Evaluate every rule and collect every match.

    A record can escalate for more than one reason, and the reviewer wants all
    of them: E2 plus E3 on the same message says the model read the blast
    radius correctly *and* the wording backs it up.
    """
    reasons: list[Reason] = []

    if pipeline_error is not None:
        reasons.append(Reason("E6", f"Pipeline failure: {pipeline_error}"))

    if analysis is None:
        return reasons

    text = _searchable_text(analysis, body)

    if analysis.confidence < confidence_threshold:
        reasons.append(
            Reason(
                "E1",
                f"Confidence {analysis.confidence:.2f} is below the "
                f"{confidence_threshold:.2f} review threshold.",
            )
        )

    if analysis.urgency.blast_radius in {"multiple_users", "all_users"}:
        reasons.append(
            Reason(
                "E2",
                f"Blast radius is {analysis.urgency.blast_radius}; impact "
                "extends beyond a single user.",
            )
        )

    if outage_hits := _matched(text, OUTAGE_PHRASES):
        reasons.append(
            Reason("E3", "Outage language present: " + ", ".join(sorted(outage_hits)))
        )

    if security_hits := _matched(text, SECURITY_INCIDENT_PHRASES):
        reasons.append(
            Reason(
                "E5",
                "Security signal present: " + ", ".join(sorted(security_hits)),
            )
        )

    discrepancy = billing_discrepancy(analysis)
    if (
        analysis.category == "Billing Issue"
        and discrepancy is not None
        and discrepancy > billing_threshold
    ):
        currency = analysis.monetary.currency or "USD"
        reasons.append(
            Reason(
                "E4",
                f"Billing discrepancy of {discrepancy:,.2f} {currency} exceeds "
                f"the {billing_threshold:,.0f} threshold.",
            )
        )

    # Stable, auditable ordering regardless of evaluation order.
    return sorted(reasons, key=lambda reason: reason.code)


# --------------------------------------------------------------------------
# combined outcome
# --------------------------------------------------------------------------
@dataclass
class RulesOutcome:
    priority: PriorityLevel
    intended_queue: str
    final_queue: str
    routing_rule_id: str
    escalated: bool
    reasons: list[Reason] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def apply_rules(
    analysis: LLMAnalysis | None,
    body: str,
    *,
    confidence_threshold: float = 0.70,
    billing_threshold: float = 500.0,
    pipeline_error: str | None = None,
) -> RulesOutcome:
    """Run priority, routing, and escalation, and reconcile them."""
    priority_outcome = derive_priority(
        analysis, body, billing_threshold=billing_threshold
    )
    routing_outcome = route(analysis, body)
    reasons = evaluate_escalations(
        analysis,
        body,
        confidence_threshold=confidence_threshold,
        billing_threshold=billing_threshold,
        pipeline_error=pipeline_error,
    )

    warnings: list[str] = []
    if analysis is not None and priority_outcome.priority != analysis.priority_signal:
        warnings.append(
            f"Priority raised from model signal {analysis.priority_signal} to "
            f"{priority_outcome.priority} by rule floor "
            f"({priority_outcome.reason})."
        )

    rule_id = routing_outcome.routing_rule_id
    low_confidence = any(reason.code == "E1" for reason in reasons)
    if low_confidence or analysis is None:
        # R-FALLBACK supersedes the category rule, but the queue that rule
        # chose is retained as `intended_queue` for the reviewer.
        if rule_id != "R-FALLBACK":
            warnings.append(
                f"R-FALLBACK superseded {rule_id}; intended queue "
                f"{routing_outcome.intended_queue} preserved for review."
            )
        rule_id = "R-FALLBACK"

    escalated = bool(reasons)
    final_queue = "Human Escalation" if escalated else routing_outcome.intended_queue

    return RulesOutcome(
        priority=priority_outcome.priority,
        intended_queue=routing_outcome.intended_queue,
        final_queue=final_queue,
        routing_rule_id=rule_id,
        escalated=escalated,
        reasons=reasons,
        warnings=warnings,
    )
