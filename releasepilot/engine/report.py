"""Versioned JSON report plus a short human summary. Both are exports of the database."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from .. import outcomes
from ..files import atomic, save

REPORT_SCHEMA = "releasepilot.engine.report/3"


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


def reference(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def public(document: dict[str, Any]) -> dict[str, Any]:
    """One export boundary, including when rebuilding a historical private record."""
    view = {
        key: document.get(key)
        for key in (
            "run_id",
            "historical_verdict",
            "verdict",
            "reason_code",
            "dispatch_outcome",
            "remediation_outcome",
            "recovery",
            "duration_s",
            "writes_dispatched",
            "write_uncertain",
        )
    }
    view.update(schema=REPORT_SCHEMA, proposal=None, approval=None)
    view["operation_ref"] = reference(document.get("operation_id") or document["run_id"])
    view["assertions"] = [
        dict(ref=reference(a["id"]), result=a["result"], code=a["code"])
        for a in document.get("assertions", [])
    ]
    view["verifications"] = [
        {"verdict": v["verdict"], "reason_code": v.get("reason_code")}
        for v in document.get("verifications", [])
    ]
    if original := document.get("original_verification"):
        view["original_verification"] = {
            key: original.get(key) for key in ("verdict", "reason_code", "business", "committed")
        }
    if proposal := document.get("proposal"):
        view["proposal"] = {
            k: v
            for k in ("digest", "review_sha256")
            if isinstance(v := proposal.get(k), str) and re.fullmatch("[0-9a-f]{64}", v)
        }
        view["approval"] = {"state": document["approval"]["state"]}
    return view


def summary(document: dict[str, Any]) -> str:
    d = public(document)
    lines = [
        "# Verification",
        "",
        f"Run `{d['run_id']}`",
        f"Verdict: **{d['verdict']}** (`{d['reason_code']}`)",
        f"Dispatch: {d['dispatch_outcome']}",
        f"Remediation: {d['remediation_outcome']}",
    ]
    if d["verdict"] == "inconclusive":
        lines.append("An inconclusive result is not a pass.")
    lines += [f"- {a['ref']} {a['result']} ({a['code']})" for a in d["assertions"]]
    if proposal := d["proposal"]:
        lines += [
            "",
            "## Proposed operation",
            f"Digest: `{proposal.get('digest')}`",
            f"Approval state: {d['approval']['state']}",
        ]
        if "review_sha256" in proposal:
            lines.append(f"Read privately with `releasepilot target review {d['run_id']}` before approving.")
        else:
            lines.append("Historical plan. New review required.")
    lines += [
        f"- attempt {i}: {v['verdict']} ({v['reason_code']})" for i, v in enumerate(d["verifications"], 1)
    ]
    if d["recovery"]:
        lines.append(f"Recovery: **{d['recovery']}**")
    return "\n".join(lines) + "\n"


def export(directory: Path, document: dict[str, Any]) -> None:
    save(directory / "report.json", public(document))
    atomic(directory / "summary.md", summary(document))
