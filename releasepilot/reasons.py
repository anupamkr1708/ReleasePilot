"""Typed outcome codes.

A code is attached where the event happens (parser, browser boundary, provider
adapter, assertion). Human-readable messages travel next to it and may change.
Aggregates and metrics key on the code and its category, never on message text.
"""
from enum import StrEnum


class Reason(StrEnum):
    # Conclusive business verdicts (the assertion ran on complete evidence).
    ASSERTION_PASS = "assertion_pass"
    ASSERTION_REGRESSION = "assertion_regression"
    ASSERTION_FAILED_REQUEST = "assertion_failed_request"
    # Planner and provider boundary.
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    PROVIDER_TIMEOUT = "provider_timeout"
    PLANNER_BUDGET_EXHAUSTED = "planner_budget_exhausted"
    PLANNER_FINISHED = "planner_finished"
    PLANNER_BLOCKED = "planner_blocked"
    RECEIPT_HANDOFF = "receipt_handoff"
    BASELINE_COMPLETE = "baseline_complete"
    # Browser and tool boundary.
    BROWSER_TOOL_TIMEOUT = "browser_tool_timeout"
    BROWSER_TOOL_ERROR = "browser_tool_error"
    BROWSER_STEP_LIMIT = "browser_step_limit"
    BROWSER_UNAVAILABLE = "browser_unavailable"
    JOURNEY_TIMEOUT = "journey_timeout"
    MCP_SCHEMA_CHANGED = "mcp_schema_changed"
    # Control selection.
    STALE_CONTROL = "stale_control"
    AMBIGUOUS_CONTROL = "ambiguous_control"
    INVALID_ACTION = "invalid_action"
    # Added in 1.2: the hosted action boundary, one code per distinguishable failure.
    PROVIDER_MISSING_OUTPUT = "provider_missing_output"  # no parsed action / tool arguments came back
    PROVIDER_SCHEMA_INVALID = "provider_schema_invalid"  # output arrived but failed the wire schema
    UNKNOWN_CANDIDATE = "unknown_candidate"  # an id that was never offered
    STALE_CANDIDATE = "stale_candidate"  # an id offered for an earlier snapshot
    INCOMPATIBLE_FIELDS = "incompatible_fields"  # fields that cannot go together for the chosen action
    DECLARED_INTENT_MISMATCH = "declared_intent_mismatch"  # model declared an effect the goal does not want; nothing dispatched
    # Evidence.
    EVIDENCE_MISSING = "evidence_missing"
    EVIDENCE_MISMATCH = "evidence_mismatch"
    EVIDENCE_AMBIGUOUS = "evidence_ambiguous"
    PAGE_IDENTITY = "page_identity"
    WRONG_CUSTOMER = "wrong_customer"
    WRONG_BUSINESS_ACTION = "wrong_business_action"
    # Ambiguous submission: dispatch began but the reply was not trustworthy.
    SUBMISSION_PERSISTED_UNVERIFIED = "submission_persisted_unverified"
    SUBMISSION_NOT_COMMITTED = "submission_not_committed"
    SUBMISSION_UNKNOWN = "submission_unknown"
    SUBMISSION_LIMIT = "submission_limit"
    # Verification after remediation.
    VERIFICATION_ERROR = "verification_error"


CATEGORY = {
    Reason.ASSERTION_PASS: "conclusive",
    Reason.ASSERTION_REGRESSION: "conclusive",
    Reason.ASSERTION_FAILED_REQUEST: "conclusive",
    Reason.PROVIDER_UNAVAILABLE: "provider",
    Reason.PROVIDER_TIMEOUT: "provider",
    Reason.PLANNER_BUDGET_EXHAUSTED: "budget",
    Reason.PLANNER_FINISHED: "planner_stop",
    Reason.PLANNER_BLOCKED: "planner_stop",
    Reason.RECEIPT_HANDOFF: "planner_stop",
    Reason.BASELINE_COMPLETE: "planner_stop",
    Reason.BROWSER_TOOL_TIMEOUT: "browser",
    Reason.BROWSER_TOOL_ERROR: "browser",
    Reason.BROWSER_STEP_LIMIT: "budget",
    Reason.BROWSER_UNAVAILABLE: "browser",
    Reason.JOURNEY_TIMEOUT: "budget",
    Reason.MCP_SCHEMA_CHANGED: "browser",
    Reason.STALE_CONTROL: "control",
    Reason.AMBIGUOUS_CONTROL: "control",
    Reason.INVALID_ACTION: "control",
    Reason.PROVIDER_MISSING_OUTPUT: "provider_output",
    Reason.PROVIDER_SCHEMA_INVALID: "provider_output",
    Reason.UNKNOWN_CANDIDATE: "control",
    Reason.STALE_CANDIDATE: "control",
    Reason.INCOMPATIBLE_FIELDS: "control",
    Reason.DECLARED_INTENT_MISMATCH: "control",
    Reason.EVIDENCE_MISSING: "evidence",
    Reason.EVIDENCE_MISMATCH: "evidence",
    Reason.EVIDENCE_AMBIGUOUS: "evidence",
    Reason.PAGE_IDENTITY: "evidence",
    Reason.WRONG_CUSTOMER: "wrong_customer",
    Reason.WRONG_BUSINESS_ACTION: "wrong_action",
    Reason.SUBMISSION_PERSISTED_UNVERIFIED: "submission",
    Reason.SUBMISSION_NOT_COMMITTED: "submission",
    Reason.SUBMISSION_UNKNOWN: "submission",
    Reason.SUBMISSION_LIMIT: "submission",
    Reason.VERIFICATION_ERROR: "browser",
}

# Messages that older code raised as bare strings. Used only to give a code to
# an exception raised outside the typed sites and to render historical rows.
LEGACY = {
    "model_call_limit": Reason.PLANNER_BUDGET_EXHAUSTED,
    "model_providers_unavailable": Reason.PROVIDER_UNAVAILABLE,
    "planner_blocked": Reason.PLANNER_BLOCKED,
    "tool_error": Reason.BROWSER_TOOL_ERROR,
    "TimeoutError": Reason.BROWSER_TOOL_TIMEOUT,
    "stale_or_invalid_ref": Reason.STALE_CONTROL,
    "ambiguous_control": Reason.AMBIGUOUS_CONTROL,
    "ambiguous_ref": Reason.EVIDENCE_AMBIGUOUS,
    "ambiguous_receipt": Reason.EVIDENCE_AMBIGUOUS,
    "ambiguous_selection": Reason.EVIDENCE_AMBIGUOUS,
    "page_identity_or_size": Reason.PAGE_IDENTITY,
    "snapshot_format": Reason.PAGE_IDENTITY,
    "mcp_schema_changed": Reason.MCP_SCHEMA_CHANGED,
    "browser_action_limit": Reason.BROWSER_STEP_LIMIT,
    "declared_intent_mismatch": Reason.DECLARED_INTENT_MISMATCH,
    "unexpected_intent": Reason.INCOMPATIBLE_FIELDS,
    "unexpected_why": Reason.INCOMPATIBLE_FIELDS,
    "invalid_value": Reason.INVALID_ACTION,
    "unexpected_ref": Reason.INVALID_ACTION,
    "api_payload_size": Reason.EVIDENCE_MISMATCH,
    "FileNotFoundError": Reason.BROWSER_UNAVAILABLE,
    "PermissionError": Reason.BROWSER_UNAVAILABLE,
}


def from_legacy(message):
    """Best-effort code for an old free-text reason. Returns None if unknown."""
    return LEGACY.get(str(message))


def category(code):
    try:
        return CATEGORY[Reason(code)]
    except (ValueError, KeyError):
        return "unclassified"


def is_conclusive(code):
    return category(code) == "conclusive"


# Pre-dispatch refusals of a model's choice. None of them had a side effect. They are
# the codes a single bounded correction may answer (see model.decide).
CORRECTABLE = frozenset(
    {
        Reason.UNKNOWN_CANDIDATE,
        Reason.STALE_CANDIDATE,
        Reason.INCOMPATIBLE_FIELDS,
        Reason.DECLARED_INTENT_MISMATCH,
        Reason.PROVIDER_SCHEMA_INVALID,
    }
)

# Why a planner may stop without acting. Only these count as a genuine abstention.
ABSTAIN_REASONS = frozenset({"ambiguous_controls", "no_matching_control", "goal_unsupported"})
