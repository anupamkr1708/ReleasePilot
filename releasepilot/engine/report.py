"""Versioned JSON report plus a short human summary. Both are exports of the database."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .. import outcomes
from ..files import atomic, save

REPORT_SCHEMA = "releasepilot.engine.report/2"


def compose(
    record: dict[str, Any],
    operation: dict[str, Any] | None,
    history: list[dict[str, Any]],
    verifications: list[dict[str, Any]],
    action_outcomes: dict[str, str],
    business: dict[str, Any] | None = None,
) -> dict[str, Any]:
    document: dict[str, Any] = {"schema": REPORT_SCHEMA, **record}
    document["proposal"] = None
    document["approval"] = None
    document["receipt"] = None
    document["verifications"] = verifications
    document["recovery"] = None
    if operation:
        state = operation["state"]
        document["proposal"] = {
            **operation["body"]["plan"],
            "digest": operation["digest"],
            "approval_id": operation["body"]["approval_id"],
            "expires_at": operation["body"]["expires_at"],
        }
        document["approval"] = {
            "state": state,
            "decided_at": operation["decided_at"],
            "decided_by": operation["decided_by"],
            "history": history,
        }
        document["receipt"] = operation["receipt"]
        if state in action_outcomes:
            last = verifications[-1]["verdict"] if verifications else None
            document["recovery"] = outcomes.derive(
                "approved", action_outcomes[state], outcomes.verification_outcome(last)
            )
        elif state == "rejected":
            document["recovery"] = "rejected"
    document["historical_verdict"] = record["verdict"]
    document["remediation_outcome"] = (
        action_outcomes.get(operation["state"], "not_attempted") if operation else "not_attempted"
    )
    document["future_test"] = None
    document["dispatch_outcome"] = business["state"] if business else "unproven_legacy"
    document["original_verification"] = business["observation"] if business else None
    document["dispatch_history"] = business["events"] if business else []
    if business is None:
        document["legacy_recovery"] = document["recovery"]
        document["recovery"] = None
    return document


def summary(document: dict[str, Any]) -> str:
    lines = [
        f"# {document['target']['name']}: {document['scenario']['id']}",
        "",
        f"Run `{document['run_id']}`",
        f"Verdict: **{document['verdict']}** (`{document['reason_code']}`)",
    ]
    if document["verdict"] == "inconclusive":
        lines.append("Inconclusive means no conclusion either way; it is not a pass.")
    lines += [f"Dispatch: {document['dispatch_outcome']}", f"Remediation: {document['remediation_outcome']}"]
    if document["assertions"]:
        lines += ["", "## Assertions", ""]
        for a in document["assertions"]:
            detail = (
                f"expected {a['expected']!r}, saw {a['actual']!r}" if a["result"] == "failed" else a["code"]
            )
            lines.append(f"- {a['result']}: `{a['id']}` on {a['evidence']} [{a['evidence_id']}] {detail}")
    incident = document.get("incident")
    if incident:
        lines += [
            "",
            "## Incident",
            "",
            f"`{incident['category']}`, severity {incident['severity']}, {incident['certainty']}",
        ]
        lines += [f"- {step}" for step in incident["investigation_steps"]]
    proposal = document.get("proposal")
    if proposal:
        lines += [
            "",
            "## Proposed operation",
            "",
            f"`{proposal['operation']}` ({proposal['remediation_id']}), "
            f"state: {document['approval']['state']}",
            f"Digest: `{proposal['digest']}`",
            "",
            "```diff",
            proposal["dry_run"].rstrip(),
            "```",
        ]
    elif document.get("proposal_unavailable"):
        lines += ["", f"No operation proposed: `{document['proposal_unavailable']}`."]
    if document.get("verifications"):
        lines += ["", "## Independent verification", ""]
        lines += [
            f"- attempt {n}: {v['verdict']} (`{v['reason_code']}`)"
            for n, v in enumerate(document["verifications"], 1)
        ]
    if document.get("recovery"):
        lines += ["", f"Recovery: **{document['recovery']}**"]
    lines += ["", f"Duration: {document['duration_s']} s", ""]
    return "\n".join(lines)


def export(directory: Path, document: dict[str, Any]) -> None:
    save(directory / "report.json", document)
    atomic(directory / "summary.md", summary(document))
