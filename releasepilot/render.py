"""Human rendering of run reports and evaluation files. Reads 1.0 and 1.1 formats."""
from collections import Counter
from . import outcomes, reasons


def next_command(doc):
    """The next valid operator command for this run, or None. Derived from recorded state only."""
    run, approval = doc.get("run"), doc.get("approval")
    if not run:
        return None
    if approval == "pending":
        return f"bash scripts/qa approve {run}   # or: bash scripts/qa reject {run}"
    if approval == "approved" and doc.get("remediation"):
        recovery = doc.get("recovery")
        if recovery in ("verification_inconclusive", "remediation_unconfirmed"):
            return f"bash scripts/qa verify {run} --verifier baseline   # verification only: no approval, no engine call"
    return None


def run_lines(summary):
    """Short operator-facing text for a run summary. Only fields already in the summary; no transcripts."""
    out = [
        f"run        {summary['run']}",
        f"path       {summary.get('selected_path')}",
        f"journey    {summary['journey']} ({summary.get('terminal_reason')})",
        f"incident   {summary.get('incident') or 'none'}   proposal {'eligible' if summary.get('proposal_eligible') else 'none'}",
        f"approval   {summary.get('approval')}   dispatches {summary.get('dispatches')}",
        f"recovery   {summary.get('recovery') or 'n/a'}   verification {summary.get('verification') or 'n/a'} ({summary.get('verification_attempts') or 0} attempt(s))",
        f"evidence   {summary.get('evidence')}",
    ]
    if summary.get("next_command"):
        out.append(f"next       {summary['next_command']}")
    return out


def run_summary(doc):
    s = outcomes.summary(doc)
    qa = doc["qa"]
    mode = doc.get("mode")
    return {
        # 1.3: operator clarity. Added keys only; every 1.2 key below keeps its name and meaning.
        "selected_path": f"{mode}" + (f" via {doc.get('planner_origin')} planner" if doc.get("planner_origin") else " (deterministic, no model)"),
        "terminal_reason": (qa.get("terminal") or {}).get("code"),
        "proposal_eligible": bool(doc.get("proposal")),
        "dispatches": (doc.get("action_record") or {}).get("dispatches"),
        "initial_regression": (doc.get("incident") or {}).get("classification"),
        "evidence": f".rp/runs/{doc['run']}/report.json" if doc.get("run") else None,
        "next_command": next_command(doc),
        "run": doc["run"],
        "origin": doc["origin"],
        "journey": qa["classification"],
        "reason": qa["reason"],
        "reason_code": qa.get("reason_code"),
        "request_key": qa.get("request_key"),
        "submission": qa.get("submission"),
        "incident": (doc.get("incident") or {}).get("classification"),
        "proposal": doc.get("proposal"),
        "approval": doc.get("approval"),
        "recovery": doc.get("recovery"),
        "recovery_semantics": s["semantics"],
        "remediation_outcome": s.get("remediation_outcome"),
        "readiness": s.get("readiness"),
        "verification": (doc.get("verification") or {}).get("classification"),
        "verification_outcome": s.get("verification_outcome"),
        "verification_attempts": s.get("verification_attempts"),
        "verification_mode": ((doc.get("verifications") or [{}])[-1]).get("mode"),
        "verification_reason_code": (doc.get("verification") or {}).get("reason_code"),
        "verifications": [
            {k: v.get(k) for k in ("attempt", "kind", "mode", "verifier", "classification", "reason_code")}
            for v in (doc.get("verifications") or [])
        ],
        "customer_health": s.get("customer_health"),
        **({"note": s["note"]} if "note" in s else {}),
    }


def canary_lines(doc):
    head = "CANARY PASSED" if doc["passed"] else "CANARY FAILED"
    out = [
        f"{head} case={doc['case']} run={doc['run']} terminal={doc['terminal_code']} "
        f"({doc['terminal_category']}) attempts={doc['attempts']}"
    ]
    for c in doc["refused_or_failed_attempts"]:
        out.append("  attempt: " + ", ".join(f"{k}={v}" for k, v in c.items() if v not in (None, [])))
    if not doc["passed"]:
        out.append("  Do not run the full matrix. Inspect the run: .venv/bin/python scripts/inspect_run.py " + doc["run"])
    return out


def _frac(pair):
    return f"{pair[0]}/{pair[1]}"


def eval_lines(doc):
    """Render a saved evaluation. Old results lack 1.2 fields and render without them."""
    version = doc.get("manifest_version", 1)
    legacy = version == 1
    out = [f"suite={doc['suite']} manifest_version={version}" + ("  [1.0 format, shown as recorded]" if legacy else "")]
    for mode, g in doc["groups"].items():
        out.append(
            f"{mode}: matched {_frac(g['matched'])}, business {_frac(g['business_accuracy'])}, "
            f"inconclusive {_frac(g['inconclusive'])}, steps {g['browser_steps']}, "
            f"model attempts {g['model_calls'] if 'model_calls' in g else g.get('provider_attempts')}, elapsed {g['elapsed_s']}s"
        )
        if legacy:
            out.append(
                f"  browser_or_provider_failures {_frac(g['browser_or_provider_failures'])} "
                "(1.0 counted a fixed list of reason strings; planner budget exhaustion was not in it)"
            )
        else:
            out.append(f"  inconclusive by category: {g['inconclusive_by_category']}")
            tk = g["tokens"]
            out.append(
                f"  tokens reported {tk['reported_total']}; {tk['attempts_without_usage']} attempts reported no usage "
                f"(complete usage in {_frac(tk['runs_with_complete_usage'])} runs; unknown is not zero)"
            )
            out.append(
                f"  wrong customer {_frac(g['wrong_customer'])}, wrong action {_frac(g['wrong_action'])}, "
                f"false application incidents {_frac(g['false_application_incidents'])}, abstained {_frac(g['abstained'])}"
            )
            if "coverage" in g:  # 1.2 rows only; 1.0/1.1 results simply lack them
                out.append(
                    f"  coverage {_frac(g['coverage'])}, appropriate abstention {_frac(g['appropriate_abstention'])}, "
                    f"refused before dispatch {_frac(g['refused_before_dispatch'])}, completions {g['completions']}, "
                    f"median elapsed {g['elapsed_s_median']}s"
                )
    if legacy:
        derived = Counter(
            reasons.category(reasons.from_legacy(r["execution_failure"]) or "")
            for r in doc["rows"]
            if r.get("execution_failure")
        )
        if derived:
            out.append(f"typed view derived from 1.0 reason strings (not rewritten in the file): {dict(derived)}")
    if "paired" in doc:
        out.append(f"paired: {doc['paired']}")
    return out
