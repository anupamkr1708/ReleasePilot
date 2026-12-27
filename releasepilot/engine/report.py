"""Versioned JSON report plus a short human summary. Both are exports of the database."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .. import outcomes
from ..files import atomic, save
from .errors import Refused
from .store import Snapshot

REPORT_SCHEMA = "releasepilot.engine.report/3"


def from_snapshot(snapshot: Snapshot, outcomes_by_state: dict[str, str]) -> dict[str, Any]:
    operation = json.loads(snapshot.operation) if snapshot.operation else None
    if operation:
        operation["body"] = json.loads(operation["body"])
        operation["receipt"] = json.loads(operation["receipt"] or "null")
    business = json.loads(snapshot.business) if snapshot.business else None
    if business:
        business["observation"] = json.loads(business["observation"] or "null")
    return compose(
        json.loads(snapshot.record),
        operation,
        [json.loads(h) for h in snapshot.history],
        [json.loads(v) for v in snapshot.verifications],
        outcomes_by_state,
        business,
    )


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
    # Publish the descriptor last. A failed pair can always be rebuilt from SQLite.
    body = json.dumps(public(document), indent=2, ensure_ascii=True) + "\n"
    md = summary(document)
    try:
        if directory.parent.is_symlink() or directory.is_symlink():
            raise OSError
        atomic(directory / "report.json", body)
        atomic(directory / "summary.md", md)
        save(
            directory / "pair.json",
            {
                "schema": "pair/1",
                "report": hashlib.sha256(body.encode()).hexdigest(),
                "summary": hashlib.sha256(md.encode()).hexdigest(),
            },
        )
    except OSError as exc:
        raise Refused("export_incomplete", "use show to rebuild the report") from exc


def read_pair(directory: Path) -> tuple[dict[str, Any], str]:
    try:
        stamp = (directory / "pair.json").read_bytes()
        body = (directory / "report.json").read_bytes()
        md = (directory / "summary.md").read_bytes()
        if stamp == (directory / "pair.json").read_bytes() and json.loads(stamp) == {
            "schema": "pair/1",
            "report": hashlib.sha256(body).hexdigest(),
            "summary": hashlib.sha256(md).hexdigest(),
        }:
            return json.loads(body), md.decode()
    except (ValueError, OSError) as exc:
        raise Refused("export_incomplete", "missing report pair") from exc
    raise Refused("export_incomplete", "report files have different revisions")
