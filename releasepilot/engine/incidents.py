"""Typed incidents derived from assertion results and evidence statuses only.

No log text is read and no message is matched: the category follows from which typed
check failed or could not be made.
"""

from __future__ import annotations

import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict

from .assertions import AssertionResult, Evidence, Verdict
from .evidence import now

Category = Literal[
    "assertion_failed",
    "entity_not_found",
    "response_failed",
    "response_not_observed",
    "health_check_failed",
    "target_unreachable",
    "evidence_incomplete",
    "precondition_unmet",
    "browser_timeout",
    "control_unresolved",
    "browser_failure",
    "origin_violation",
]

STEPS: dict[str, list[str]] = {
    "assertion_failed": [
        "Compare each failed assertion with its cited evidence.",
        "Review the last configuration or release change.",
    ],
    "entity_not_found": [
        "Check whether the write was committed, using the correlation id.",
        "Inspect the persistence path for the failed entity.",
    ],
    "response_failed": [
        "Read the service's structured logs for the request time.",
        "Check dependencies of the failing endpoint.",
    ],
    "response_not_observed": ["Confirm the journey triggered the declared request."],
    "health_check_failed": ["Check service state before verifying again."],
    "target_unreachable": ["Check that the service is running and the origin is correct."],
    "evidence_incomplete": ["Restore the unavailable evidence source and verify again."],
    "precondition_unmet": ["Restore the declared initial state and verify again."],
    "browser_timeout": ["Check target latency against the scenario budget."],
    "control_unresolved": ["Compare the scenario locators with the current page."],
    "browser_failure": ["Check the browser runtime and verify again."],
    "origin_violation": ["Treat the page as compromised or misconfigured; check redirects."],
}


class Incident(BaseModel):
    model_config = ConfigDict(extra="forbid")

    incident_id: str
    target_id: str
    scenario_id: str
    run_id: str
    category: Category
    severity: str
    certainty: Literal["confirmed", "inconclusive"]
    detection: Literal["assertion", "health_check", "evidence_status", "browser_observation"]
    evidence_ids: list[str]
    failed_assertions: list[str]
    unresolved_assertions: list[str]
    detected_at: str
    investigation_steps: list[str]
    actionable: bool = False


def build(
    *,
    run_id: str,
    target_id: str,
    scenario_id: str,
    severity: str,
    verdict: Verdict,
    reason_code: str,
    results: list[AssertionResult],
    evidence: list[Evidence],
) -> Incident | None:
    if verdict == "pass":
        return None
    failed = [r for r in results if r.result == "failed"]
    unresolved = [r for r in results if r.result == "indeterminate"]
    category: Category
    detection: str = "assertion"
    if verdict == "failed_request":
        category = "response_failed"
    elif verdict == "functional_regression":
        missing = any(r.code == "entity_not_found" for r in failed)
        category = "entity_not_found" if missing else "assertion_failed"
    elif reason_code in ("health_check_failed", "target_unreachable"):
        category, detection = reason_code, "health_check"  # type: ignore[assignment]
    elif reason_code in (
        "precondition_unmet",
        "origin_violation",
        "browser_timeout",
        "control_unresolved",
        "browser_failure",
    ):
        category, detection = reason_code, "browser_observation"  # type: ignore[assignment]
        if reason_code == "precondition_unmet":
            detection = "assertion"
    elif any(r.code == "response_not_observed" for r in unresolved):
        category, detection = "response_not_observed", "evidence_status"
    else:
        category, detection = "evidence_incomplete", "evidence_status"
    cited = {r.evidence_id for r in failed + unresolved if r.evidence_id}
    return Incident.model_validate(
        {
            "incident_id": f"inc_{uuid.uuid4().hex[:16]}",
            "target_id": target_id,
            "scenario_id": scenario_id,
            "run_id": run_id,
            "category": category,
            "severity": severity,
            "certainty": "inconclusive" if verdict == "inconclusive" else "confirmed",
            "detection": detection,
            "evidence_ids": [e.evidence_id for e in evidence if e.evidence_id in cited],
            "failed_assertions": [r.id for r in failed],
            "unresolved_assertions": [r.id for r in unresolved],
            "detected_at": now(),
            "investigation_steps": STEPS[category],
        }
    )
