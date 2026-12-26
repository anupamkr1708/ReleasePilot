"""Typed observations about a recovery and the one function that derives the overall outcome.

Observations are kept separate because they can be known independently:

  incident verdict      what the original journey proved
  approval              not_requested | pending | approved | rejected
  remediation.outcome   what is known about the approved action
  remediation.readiness whether the service was observed ready
  verification.outcome  what the customer journey proved afterwards
  recovery              derived from the above by derive(); never set by hand

A healthy customer journey after an unconfirmed action shows present health. It does
not show which action caused it, so those two facts never merge into "succeeded".
"""

from typing import Any

# What is known about the approved action.
SUCCEEDED = "succeeded"  # the action ran against the approved target and reported success
ALREADY_SATISFIED = "already_satisfied"  # target was already in the desired state; this run wrote nothing attributable
NOT_EXECUTED = "not_executed"  # target identity or preconditions changed; nothing ran against it
UNCONFIRMED = "unconfirmed"  # could not establish whether the action ran
NOT_ATTEMPTED = "not_attempted"

# What a customer journey proved.
PASSED, FAILED, INCONCLUSIVE, NOT_RUN = "passed", "failed", "inconclusive", "not_run"

_SUCCEEDED = {"started", "applied"}
_SATISFIED = {"already_running", "already_corrected"}
_NOT_EXECUTED = {"target_changed", "precondition_changed"}
_UNCONFIRMED = {"unconfirmed", "unconfirmed_previous_attempt"}
CONCLUSIVE_FAIL = {"functional_regression", "failed_request", "service_unavailable"}


def action_outcome(result: str | None, *, reply_lost: bool = False, prior: str | None = None) -> str:
    """Map a raw action result string to a typed outcome.

    reply_lost: the first engine reply was lost and a later read-only reconciliation
    produced `result`. A reconciled "already running" then cannot show whether our
    command started it. prior: the previous outcome when a resume re-reconciles.
    """
    if result in _SUCCEEDED:
        return SUCCEEDED
    if result in _UNCONFIRMED:
        return UNCONFIRMED
    if result in _SATISFIED:
        return UNCONFIRMED if reply_lost or prior == UNCONFIRMED else ALREADY_SATISFIED
    if result in _NOT_EXECUTED:
        return NOT_EXECUTED
    # An exception raised before any write (ledger, patch identity, expiry) is a refusal.
    if result == "ValueError":
        return NOT_EXECUTED
    return UNCONFIRMED


def verification_outcome(classification: str | None) -> str:
    if classification is None:
        return NOT_RUN
    if classification == "pass":
        return PASSED
    if classification in CONCLUSIVE_FAIL:
        return FAILED
    return INCONCLUSIVE


def customer_health(verification: str) -> str:
    """Present customer health from the latest verification, independent of cause."""
    return {PASSED: "healthy", FAILED: "unhealthy", INCONCLUSIVE: "unknown", NOT_RUN: "not_checked"}[
        verification
    ]


def derive(approval: str, action: str | None, verification: str | None) -> str | None:
    """Overall recovery outcome. Returns None while there is nothing to derive."""
    if approval == "rejected":
        return "rejected"
    if approval != "approved":
        return None
    if action in (None, NOT_ATTEMPTED):
        return "approved"
    if action == NOT_EXECUTED:
        return "not_executed"
    if action == UNCONFIRMED:
        return "remediation_unconfirmed"
    if verification in (None, NOT_RUN):
        return "approved"
    if verification == INCONCLUSIVE:
        return "verification_inconclusive"
    if verification == FAILED:
        return "failed"
    return "succeeded" if action == SUCCEEDED else "recovered_unattributed"


def summary(doc: dict[str, Any]) -> dict[str, Any]:
    """Typed summary of a report. Reads both 1.0 reports and current ones.

    A report without report_schema was written by 1.0. Its stored `recovery` is shown
    unchanged and flagged; typed fields are derived for display only and marked so.
    """
    legacy = doc.get("report_schema", 1) < 2
    rem = doc.get("remediation") or {}
    ver = doc.get("verification") or {}
    out: dict[str, Any] = {
        "semantics": "legacy_1.0" if legacy else "typed_1.1",
        "approval": doc.get("approval"),
        "recovery": doc.get("recovery"),
    }
    if rem:
        out["remediation_outcome"] = rem.get("outcome") or action_outcome(rem.get("result"))
        out["readiness"] = rem.get("readiness") or (
            "not_applicable"  # a source patch has no service readiness
            if rem.get("result") in ("applied", "already_corrected")
            else {True: "ready", False: "not_ready", None: "unknown"}[rem.get("ready")]
        )
    if ver:
        out["verification_outcome"] = verification_outcome(ver.get("classification"))
        out["customer_health"] = customer_health(out["verification_outcome"])
        out["verification_attempts"] = len(doc.get("verifications") or [ver])
    if legacy:
        out["derived_fields"] = [k for k in ("remediation_outcome", "readiness", "verification_outcome", "customer_health") if k in out]
        if doc.get("recovery") == "failed" and ver.get("classification") == "inconclusive":
            out["note"] = (
                "1.0 report: 'failed' also covered an inconclusive verification. "
                "The verification here was inconclusive, not a confirmed customer regression."
            )
    return out
