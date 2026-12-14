"""One authoritative answer to: may this run receive a verification-only retry?

1.3 (P0.2). `releasepilot verify RUN`, `releasepilot verify RUN --check` and the acceptance
script all go through `evaluate()`. It is a pure function of three durable records (the
checkpointed graph state, the single-use approvals ledger and the rendered report), so it can be
tested without a browser, a broker or a target.

Rules, in order. The first failing rule names the refusal; nothing is mutated either way.

  * the id must be a canonical run UUID that exists in durable state and agrees with the report;
  * the approval flow must have finished and the operator must have approved it;
  * a remediation must be recorded, and the ledger must agree (approved, at most one dispatch);
  * the verification history must be well formed and the rendered report must match it.

A missing or malformed field is never read as permission: it is a refusal that says what to do.
Legacy 1.0 runs (no `report_schema`) are accepted through the existing migration policy:
`reverify` derives their typed remediation fields once and marks them `derived_from_legacy`.
A run that already passed is eligible: a repeated verification-only attempt is legitimate.
"""
from dataclasses import dataclass, field

# Typed refusal codes. They are stable: scripts and tests match on them.
MALFORMED_RUN_ID = "malformed_run_id"
UNKNOWN_RUN = "unknown_run"
STATE_MALFORMED = "state_malformed"
IDENTITY_MISMATCH = "identity_mismatch"
APPROVAL_PENDING = "approval_pending"
APPROVAL_REJECTED = "approval_rejected"
NOT_APPROVED = "not_approved"
NO_REMEDIATION = "no_remediation"
LEDGER_MISMATCH = "ledger_mismatch"
DISPATCH_ANOMALY = "dispatch_anomaly"
HISTORY_MALFORMED = "history_malformed"
REPORT_MISSING = "report_missing"
REPORT_MALFORMED = "report_malformed"
REPORT_STALE = "report_stale"
BUSY = "state_busy"

# Process exit status of `releasepilot verify` when it refuses. Distinct from 2 (usage/environment).
EXIT_INELIGIBLE = 4

_NEXT = {
    MALFORMED_RUN_ID: "pass the run id printed by `run` (a canonical UUID)",
    UNKNOWN_RUN: "check the run id and RP_STATE; `run` prints the report path",
    STATE_MALFORMED: "the durable state is incomplete; do not verify it. Inspect with scripts/inspect_run.py RUN",
    IDENTITY_MISMATCH: "the stored state or report belongs to another run; do not verify it",
    APPROVAL_PENDING: "decide first: `releasepilot approve RUN` or `releasepilot reject RUN`",
    APPROVAL_REJECTED: "a rejected run has nothing to verify; start a new run if the incident persists",
    NOT_APPROVED: "this run never had a remediation approved; verification-only retries need an approved remediation",
    NO_REMEDIATION: "this run recorded no remediation (it passed, or no action was proposed); there is nothing to re-verify",
    LEDGER_MISMATCH: "the approvals ledger does not show an approved action for this run; do not verify it",
    DISPATCH_ANOMALY: "the ledger counts more than one dispatch for this run; stop and inspect it, do not retry",
    HISTORY_MALFORMED: "the verification history is out of sequence; inspect with scripts/inspect_run.py RUN",
    REPORT_MISSING: "run `releasepilot resume RUN` to rewrite the report from durable state, then retry",
    REPORT_MALFORMED: "run `releasepilot resume RUN` to rewrite the report from durable state, then retry",
    REPORT_STALE: "run `releasepilot resume RUN` to rewrite the report from durable state, then retry",
    BUSY: "another process holds this run; wait for it to finish",
}


@dataclass
class Eligibility:
    eligible: bool
    code: str
    reason: str
    run: str | None = None
    facts: dict = field(default_factory=dict)

    @property
    def next(self):
        return None if self.eligible else _NEXT.get(self.code)

    def as_dict(self):
        out = {"eligible": self.eligible, "code": self.code, "reason": self.reason, "run": self.run, "facts": self.facts}
        if self.next:
            out["next"] = self.next
        return out


class Ineligible(ValueError):
    """Raised by `reverify` when the run may not be verified. Subclasses ValueError so older callers still work."""

    def __init__(self, result):
        super().__init__(f"{result.code}: {result.reason}")
        self.result = result


def _no(code, reason, rid=None, **facts):
    return Eligibility(False, code, reason, rid, facts)


def attempts(doc):
    """Verification attempts recorded in a state or report document (legacy-aware)."""
    history = doc.get("verifications")
    if isinstance(history, list):
        return len(history)
    return 1 if doc.get("verification") else 0


def evaluate(rid, values, pending, record, report_doc, report_error=None):
    """Decide eligibility from durable records only.

    values      checkpointed graph state (dict) or None if the run is unknown
    pending     True while the graph still has a next node (an unresolved approval interrupt)
    record      the approvals-ledger row (dict, with `dispatches` None for a pre-1.1 ledger) or None
    report_doc  parsed report.json, or None
    report_error  None, "missing" or "malformed" when report_doc is None
    """
    if not isinstance(values, dict) or not values:
        return _no(UNKNOWN_RUN, "no durable state exists for this run", rid)
    if not isinstance(values.get("scenario"), str) or not isinstance(values.get("mode"), str):
        return _no(STATE_MALFORMED, "the stored run state lacks its scenario or mode", rid)
    if values.get("run") != rid:
        return _no(IDENTITY_MISMATCH, "the stored state names a different run", rid)
    approval = values.get("approval")
    if pending or approval == "pending":
        return _no(APPROVAL_PENDING, "the operator has not decided this run's proposal yet", rid, approval=approval)
    if approval == "rejected":
        return _no(APPROVAL_REJECTED, "the operator rejected this run's proposal", rid, approval=approval)
    if approval != "approved":
        return _no(NOT_APPROVED, f"approval is {approval!r}, not 'approved'", rid, approval=approval)
    remediation = values.get("remediation")
    if not isinstance(remediation, dict) or not remediation:
        return _no(NO_REMEDIATION, "no remediation was recorded for this run", rid, approval=approval)
    if not isinstance(remediation.get("result"), str):
        return _no(STATE_MALFORMED, "the recorded remediation has no result", rid)

    if record is None or record.get("decision") != "approved":
        return _no(LEDGER_MISMATCH, "the approvals ledger holds no approved decision for this run", rid)
    dispatches = record.get("dispatches")
    if dispatches is not None and dispatches > 1:
        return _no(DISPATCH_ANOMALY, f"the ledger counts {dispatches} dispatches for this run", rid, dispatches=dispatches)

    schema = values.get("report_schema", 1)
    if not isinstance(schema, int) or isinstance(schema, bool):
        return _no(STATE_MALFORMED, "the stored report_schema is not an integer", rid)
    legacy = schema < 2
    history = values.get("verifications")
    if history is None:
        if values.get("verification") and not legacy:
            return _no(HISTORY_MALFORMED, "a verification is recorded but the attempt history is missing", rid)
        history = [values["verification"]] if values.get("verification") else []
    if not isinstance(history, list) or any(not isinstance(v, dict) for v in history):
        return _no(HISTORY_MALFORMED, "the verification history is not a list of attempts", rid)
    if not legacy:
        for expected, item in enumerate(history, 1):
            if item.get("attempt") != expected:
                return _no(HISTORY_MALFORMED, f"attempt {expected} is recorded as {item.get('attempt')!r}", rid, attempts=len(history))
    n = len(history)

    if report_doc is None:
        if report_error == "malformed":
            return _no(REPORT_MALFORMED, "report.json is not valid JSON", rid)
        return _no(REPORT_MISSING, "report.json is missing for this run", rid)
    if not isinstance(report_doc, dict) or report_doc.get("run") != rid:
        return _no(IDENTITY_MISMATCH if isinstance(report_doc, dict) and report_doc.get("run") else REPORT_MALFORMED,
                   "report.json does not belong to this run", rid)
    if report_doc.get("approval") != approval or attempts(report_doc) != n:
        return _no(REPORT_STALE, f"report.json shows {attempts(report_doc)} attempt(s) and approval {report_doc.get('approval')!r}; "
                   f"durable state shows {n} and {approval!r}", rid, attempts=n)
    shown = report_doc.get("action_record")
    if isinstance(shown, dict) and dispatches is not None and shown.get("dispatches") != dispatches:
        return _no(REPORT_STALE, "report.json shows a different dispatch count than the ledger", rid, dispatches=dispatches)

    last = history[-1] if history else None
    facts = {
        "approval": approval,
        "decided_at": record.get("decided_at"),
        "dispatches": dispatches,
        "attempts": n,
        "mode": values.get("mode"),
        "origin": values.get("origin"),
        "remediation_result": remediation.get("result"),
        "legacy": legacy,
        "last_verification": (last or {}).get("classification"),
        "already_passed": bool(last) and last.get("classification") == "pass",
    }
    note = " (already passed; this appends another attempt)" if facts["already_passed"] else ""
    return Eligibility(True, "eligible", f"approved run with {n} recorded verification attempt(s){note}", rid, facts)
