#!/usr/bin/env python3
"""Print a sanitized diagnosis view of one or more saved runs. Read-only. Standard library only.

    .venv/bin/python scripts/inspect_run.py RUN_ID [RUN_ID ...]
    .venv/bin/python scripts/inspect_run.py --labels RUN_ID      # also list control names and help notes
    RP_STATE=/path/to/.rp .venv/bin/python scripts/inspect_run.py RUN_ID

Works on 1.1 and 1.2 reports. It prints only typed codes, enum fields, counts, field names
and the executor's own action fields (kind, value, intent, why). It never prints element
references, request keys, provider payloads or message text, so its output can be pasted
into an issue or a chat. With --labels it adds the page's control names and help-note text:
those come from the disposable local app, not from a provider.

For each stage (the original QA run and every verification attempt) it answers the
questions that matter first when a hosted run fails:
  * what did the planner return?       (choices, with any field that does not belong to its kind)
  * what did trusted code do with it?  (terminal code, dispatches, declared vs observed effect)
  * what did the provider boundary see? (1.2 only: attempts with raw_kind, field names, finish reason)
"""
import argparse
import json
import os
import sys
from pathlib import Path

KEEP_ACTION = ("kind", "value", "intent", "why")  # never `ref`
ATTEMPT_KEYS = (
    "provider", "model", "decision", "outcome", "reason_code", "correction", "permitted_actions",
    "raw_kind", "output_fields", "finish_reason", "error_code", "validation", "choice_kind",
    "declared_effect", "normalized", "unexpected_fields", "total_tokens", "elapsed_s",
)


def home():
    return Path(os.environ.get("RP_STATE") or Path(__file__).resolve().parents[1] / ".rp")


def misfit(action):
    """Fields set on an action kind that cannot use them (the 1.1 `unexpected_intent` pattern)."""
    kind = action.get("kind")
    out = []
    if action.get("intent") is not None and kind != "click":
        out.append(f"intent on {kind}")
    if action.get("value") is not None and kind != "select":
        out.append(f"value on {kind}")
    if action.get("why") is not None and kind != "blocked":
        out.append(f"why on {kind}")
    if action.get("ref") is not None and kind in ("inspect", "finished", "blocked"):
        out.append(f"ref on {kind}")
    return out


def stage_view(name, q, labels):
    if not q:
        return {"stage": name, "present": False}
    terminal = q.get("terminal") or {}
    out = {
        "stage": name,
        "classification": q.get("classification"),
        "mode": q.get("mode"),
        "action_contract": q.get("action_contract", "legacy_1.1"),
        "terminal": {k: terminal.get(k) for k in ("code", "category", "cause", "finish", "message", "abstain_reason") if k in terminal},
        "dispatches": (q.get("submission") or {}).get("dispatches"),
        "persisted": (q.get("submission") or {}).get("persisted"),
        "planner_decisions": q.get("planner_decisions"),
        "effect": q.get("effect"),
    }
    choices = []
    for i, c in enumerate(q.get("choices") or [], 1):
        item = {k: c.get(k) for k in KEEP_ACTION if c.get(k) is not None}
        bad = misfit(c)
        if bad:
            item["field_misfit"] = bad
        choices.append({"n": i, **item})
    out["choices"] = choices
    out["attempts"] = [
        {k: a.get(k) for k in ATTEMPT_KEYS if a.get(k) not in (None, [])} for a in (q.get("model_calls") or [])
    ]
    out["planner_trace"] = q.get("planner_trace")
    views = q.get("views") or []
    out["snapshots"] = [
        {
            "n": i,
            "selected": v.get("selected"),
            "controls": len(v.get("controls") or {}),
            "notes": len(v.get("notes") or []),
            "receipt": {k: v.get("receipt", {}).get(k) for k in ("kind", "customer", "displayed", "http", "ui_state")
                        if v.get("receipt", {}).get(k) is not None},
        }
        for i, v in enumerate(views, 1)
    ]
    if labels:
        out["snapshot_labels"] = [
            {
                "n": i,
                "controls": [f"{c.get('role')}: {c.get('label')}" + (" (disabled)" if c.get("disabled") else "")
                             for c in (v.get("controls") or {}).values()],
                "notes": v.get("notes") or [],
            }
            for i, v in enumerate(views, 1)
        ]
    return out


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("runs", nargs="+", help="run UUIDs, or NAME=UUID to label them")
    p.add_argument("--labels", action="store_true", help="include control names and help-note text")
    a = p.parse_args(argv)
    code = 0
    for spec in a.runs:
        name, _, rid = spec.rpartition("=")
        path = home() / "runs" / rid / "report.json"
        if not path.is_file():
            print(json.dumps({"case": name or rid, "run": rid, "missing": str(path)}))
            code = 1
            continue
        doc = json.loads(path.read_text())
        out = {
            "case": name or rid,
            "run": rid,
            "origin": doc.get("origin"),
            "mode": doc.get("mode"),
            "report_schema": doc.get("report_schema", 1),
            "recovery": doc.get("recovery"),
            "approval": doc.get("approval"),
            "remediation": {k: (doc.get("remediation") or {}).get(k) for k in ("result", "outcome", "readiness")} or None,
            "action_dispatches": (doc.get("action_record") or {}).get("dispatches"),
            "stages": [stage_view("qa", doc.get("qa"), a.labels)],
        }
        attempts = doc.get("verifications") or ([doc["verification"]] if doc.get("verification") else [])
        for i, v in enumerate(attempts, 1):
            entry = {"stage": f"verification[{i}]", "classification": v.get("classification"),
                     "reason_code": v.get("reason_code"), "mode": v.get("mode"), "verifier": v.get("verifier")}
            diag = v.get("diagnostics")
            if diag:  # 1.2 keeps per-attempt diagnostics
                entry.update(stage_view(f"verification[{i}]", {**diag, "classification": v.get("classification"), "mode": v.get("mode")}, False))
            elif i == len(attempts) and doc.get("verification"):  # 1.1: only the latest has full detail
                entry.update(stage_view(f"verification[{i}]", doc["verification"], a.labels))
            out["stages"].append(entry)
        print(json.dumps(out, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
