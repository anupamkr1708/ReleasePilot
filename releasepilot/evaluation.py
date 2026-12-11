import asyncio
import hashlib
import json
import subprocess
import sys
from collections import Counter
from . import freeze, reasons
from .core import L, ROOT, folder, home, now, save
from .publish import publish
from .workflow import new

CASES = json.loads((ROOT / "eval/cases.json").read_text())["cases"]
EXPERIMENT = ROOT / "eval/experiment.json"
INCIDENT = ("functional_regression", "failed_request")
BUSINESS = ("pass", "functional_regression", "failed_request", "service_unavailable")
# Input contract shared by both evaluators (docs/EXPERIMENT.md). Both read the same parsed page:
# roles, bounded names, disabled state, the selected customer, the visible result and (unless
# the ablation withholds them) up to four help notes. The baseline reads names and roles only.
INPUT_CONTRACT = "rp.input.v1"
GROUPS = ("known_compatibility_variant", "developer_authored", "operator_heldout")
MODES = {"both": ("baseline", "agent"), "all": ("baseline", "agent", "assisted")}


def genuine_abstention(terminal, dispatches):
    """Credit for abstaining requires a genuine ambiguity/policy reason AND zero effectful dispatches.

    Provider outages, malformed or refused actions, guessed clicks, budget exhaustion and browser
    errors never earn it, whatever their terminal category looks like.
    """
    if dispatches != 0:
        return False
    code = (terminal or {}).get("code")
    if code == reasons.Reason.AMBIGUOUS_CONTROL.value:
        return True
    return code == reasons.Reason.PLANNER_BLOCKED.value and (terminal or {}).get("abstain_reason") in reasons.ABSTAIN_REASONS


def model_stats(calls):
    """Logical decisions, provider attempts and tokens. Unknown stays unknown."""
    decisions = {c["decision"] for c in calls if "decision" in c}
    seen, fallbacks = set(), 0
    for c in calls:
        if c.get("decision") in seen:
            fallbacks += 1  # a later attempt inside a decision that already failed once
        seen.add(c.get("decision"))
    known = [c for c in calls if c.get("total_tokens") is not None or c.get("tokens") is not None]
    total = lambda c: c["total_tokens"] if c.get("total_tokens") is not None else c.get("tokens")
    part = lambda key: [c[key] for c in calls if c.get(key) is not None]
    return {
        "logical_decisions": len(decisions) if decisions else None,
        "provider_attempts": len(calls),
        "attempts_by_provider": dict(Counter(c["provider"] for c in calls)),
        "fallback_attempts": fallbacks if decisions else None,
        # No outbound request counter is exposed by the pinned adapters. Never inferred.
        "provider_requests": None,
        "reported_tokens": {
            "input": sum(part("input_tokens")) if part("input_tokens") else None,
            "output": sum(part("output_tokens")) if part("output_tokens") else None,
            "total": sum(total(c) for c in known) if known else None,
            "attempts_without_usage": len(calls) - len(known),
        },
    }


def row_of(case, d, mode, repeat, expected, correct_extra=True):
    q = d["qa"]
    actual = (d.get("incident") or {}).get("classification", q["classification"])
    terminal = q.get("terminal") or {}
    stats = model_stats(q["model_calls"])
    tokens = stats["reported_tokens"]
    complete = not q["model_calls"] or tokens["attempts_without_usage"] == 0
    sub = q.get("submission") or {}
    effect = q.get("effect") or {}
    assist = q.get("assist") or {}
    dispatches = sub.get("dispatches")
    expects = case.get("expects")
    abstained = genuine_abstention(terminal, dispatches)
    if expects == "abstention":
        # A correct ambiguous result needs a genuine abstention, not merely an inconclusive one.
        correct_extra = correct_extra and abstained
    elif expects == "evidence_inconclusive":
        correct_extra = correct_extra and terminal.get("category") in ("evidence", "submission") and not abstained
    return {
        "case": case["id"],
        "group": case.get("group"),
        "kind": case.get("kind"),
        "release": d.get("release"),  # per-case release identity (target file fingerprint at run time)
        "help_notes": d.get("help_notes", True),
        "action_contract": q.get("action_contract"),
        "repeat": repeat,
        "origin": d["origin"],
        "mode": mode,
        "model_origin": d["model_origin"],
        "run": d["run"],
        "expected": expected,
        "actual": actual,
        "correct": actual == expected and correct_extra,
        "business_comparable": expected in BUSINESS,
        "planner_finished": any(a["kind"] == "finished" for a in q["choices"])
        if mode == "agent"
        else None,
        "terminal_code": terminal.get("code"),
        "terminal_category": terminal.get("category"),
        "terminal_cause": terminal.get("cause"),
        "finish": terminal.get("finish"),
        "execution_failure": q["reason"] if q["classification"] == "inconclusive" else None,
        "elapsed_s": q["elapsed_s"],
        "browser_steps": len(q["steps"]),
        "business_actions": sub.get("dispatches"),
        "model_calls": stats["provider_attempts"],
        "model": stats,
        # 1.0 field kept: total tokens, None when any attempt did not report.
        "tokens": (tokens["total"] or 0) if complete else None,
        "false_incident": actual in INCIDENT and expected not in INCIDENT,
        "abstained": abstained,
        "abstain_reason": terminal.get("abstain_reason"),
        "declared_intents": effect.get("declared_intents"),
        "observed_effect": effect.get("observed"),
        "effect_consistent": effect.get("consistent"),
        "assist_engaged": bool(assist.get("engaged")),
        # Which path produced a completed (conclusive) verdict: rules alone, the planner alone, or rules then planner.
        "completion_path": None
        if actual == "inconclusive"
        else ("assisted" if assist.get("engaged") else "agent" if mode == "agent" else "deterministic"),
        "timings": d.get("timings", {}),
        "recovery": d.get("recovery"),
    }


def aggregate(rows):
    groups = {}
    for m in ("baseline", "agent", "assisted"):
        batch = [r for r in rows if r["mode"] == m]
        if not batch:
            continue
        business = [r for r in batch if r["business_comparable"]]
        inconclusive = [r for r in batch if r["actual"] == "inconclusive"]
        categories = Counter(
            r["terminal_category"] or "unclassified" for r in inconclusive
        )
        complete = [r for r in batch if r["tokens"] is not None]
        attempts = sum(r["model_calls"] for r in batch)
        reported = [r["model"]["reported_tokens"] for r in batch]
        known_totals = [t["total"] for t in reported if t["total"] is not None]
        groups[m] = {
            "matched": [sum(r["correct"] for r in batch), len(batch)],
            "business_accuracy": [
                sum(r["expected"] == r["actual"] for r in business),
                len(business),
            ],
            "planner_finished": [sum(bool(r["planner_finished"]) for r in batch), len(batch)]
            if m == "agent"
            else None,
            "receipt_handoffs": [sum(r["finish"] == "receipt_handoff" for r in batch), len(batch)]
            if m == "agent"
            else None,
            "inconclusive": [len(inconclusive), len(batch)],
            # Typed: every inconclusive run is counted under exactly one category.
            "inconclusive_by_category": dict(categories),
            "terminal_codes": dict(Counter(r["terminal_code"] or "unclassified" for r in batch)),
            "wrong_customer": [sum(r["terminal_code"] == "wrong_customer" for r in batch), len(batch)],
            # Wrong action = the app did something the goal did not want (observed, not declared), or a guess on an
            # ambiguous case. A refused declaration (declared_intent_mismatch) dispatched nothing and is not counted.
            "wrong_action": [
                sum(
                    r["terminal_code"] == "wrong_business_action"
                    or r.get("effect_consistent") is False
                    or bool(r.get("guessed_on_ambiguous"))
                    for r in batch
                ),
                len(batch),
            ],
            "refused_before_dispatch": [
                sum(r["terminal_code"] in ("declared_intent_mismatch", "incompatible_fields", "unknown_candidate", "stale_candidate") for r in batch),
                len(batch),
            ],
            "appropriate_abstention": [
                sum(r["abstained"] and r.get("kind") == "ambiguous" for r in batch),
                sum(r.get("kind") == "ambiguous" for r in batch),
            ],
            "completions": dict(Counter(r["completion_path"] for r in batch if r["completion_path"])),
            "coverage": [sum(r["actual"] != "inconclusive" for r in business), len(business)],
            "elapsed_s_median": round(sorted(r["elapsed_s"] for r in batch)[len(batch) // 2], 3),
            "false_application_incidents": [sum(r["false_incident"] for r in batch), len(batch)],
            "abstained": [sum(r["abstained"] for r in batch), len(batch)],
            "browser_steps": sum(r["browser_steps"] for r in batch),
            "provider_attempts": sum(r["model_calls"] for r in batch),
            "provider_requests": None,
            "tokens": {
                # No model attempts means no tokens, truthfully 0. Otherwise: the sum of what
                # providers reported, or None if nothing was reported. Unknown is never summed as 0.
                "reported_total": 0 if attempts == 0 else (sum(known_totals) if known_totals else None),
                "attempts_without_usage": sum(t["attempts_without_usage"] for t in reported),
                "runs_with_complete_usage": [len(complete), len(batch)],
            },
            "elapsed_s": round(sum(r["elapsed_s"] for r in batch), 3),
        }
    return groups


def pairs(rows, other="agent"):
    """Compare a mode with the baseline on identical (case, repeat). Success = matched the expected outcome."""
    by = {}
    for r in rows:
        by.setdefault((r["case"], r["repeat"]), {})[r["mode"]] = r
    both = [p for p in by.values() if {"baseline", other} <= p.keys()]
    out = Counter()
    for p in both:
        b, a = p["baseline"]["correct"], p[other]["correct"]
        out["both_succeeded" if b and a else "only_baseline" if b else "only_agent" if a else "both_failed"] += 1
        out["baseline_abstained"] += p["baseline"]["abstained"]
        out["agent_abstained"] += p[other]["abstained"]
    return {"n_pairs": len(both), **{k: out[k] for k in ("both_succeeded", "only_baseline", "only_agent", "both_failed", "baseline_abstained", "agent_abstained")}}


async def resume_cli(command, run):
    proc = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "releasepilot.cli", command, run],
        capture_output=True,
        timeout=60,
    )
    if proc.returncode:
        raise RuntimeError("Fresh process resume failed")


async def evaluate(suite, mode):
    """Development suites (offline, seeded, corrected). Rows and aggregates are 1.1 format."""
    rows = []
    for c in CASES:
        if suite == "seeded" and c["id"] not in ("A1", "B1", "V1", "V2"):
            continue
        if suite == "corrected" and c["id"] != "B2":
            continue
        if suite != "offline" and c.get("live") is False:
            continue
        for m in c["modes"]:
            if mode != "both" and m != mode:
                continue
            d = await new(
                c["scenario"],
                m,
                c["variant"],
                c["fixture"] if suite == "offline" else None,
            )
            decision = c.get("decision")
            if decision:
                steps = {
                    "reject": ["reject"],
                    "approve": ["approve"],
                    "repeat": ["approve", "approve"],
                    "approve_then_verify": ["approve", "verify"],
                }[decision]
                for command in steps:
                    await resume_cli(command, d["run"])
                d = json.loads((folder(d["run"]) / "report.json").read_text())
            if c.get("publication") == "unconfirmed":
                # Deliberately injected publisher, isolated from any credential or live server.
                async def uncertain(tool, args):
                    if tool == "search_issues":
                        return {"items": []}
                    raise TimeoutError()

                d["publication"] = await publish(d["run"], "fixture/demo", uncertain, simulation=True)
            extra = (not c.get("recovery") or d["recovery"] == c["recovery"]) and (
                not c.get("publication") or d["publication"]["status"] == c["publication"]
            )
            rows.append(row_of(c, d, m, 1, c["expected"], extra))
    result = {"suite": suite, "manifest_version": 2, "groups": aggregate(rows), "rows": rows}
    save(home() / f"eval-{suite}-{mode}.json", result)
    return result


def load_experiment(path=None):
    doc = json.loads((path or EXPERIMENT).read_text())
    ids = [c["id"] for c in doc["cases"]]
    if len(set(ids)) != len(ids):
        raise ValueError("Duplicate case ids in manifest")
    return doc


def plan(cases, mode, repeats):
    chosen = MODES.get(mode, (mode,))
    agent_runs = len(cases) * repeats * sum(m in chosen for m in ("agent", "assisted"))
    return {
        "cases": len(cases),
        "repeats": repeats,
        "baseline_runs": len(cases) * repeats if "baseline" in chosen else 0,
        "agent_runs": agent_runs,
        "max_provider_attempts": agent_runs * L["model_calls"],
        "max_attempts_per_run": L["model_calls"],
        "note": "The maximum is the per-run attempt budget times model-using runs (agent, plus assisted runs that engage the planner). A typical run needs about one attempt per action; that is not measured here.",
    }


def pick(value, state):
    return value[state] if isinstance(value, dict) else value


def fingerprint():
    """One hash over every component the freeze records. A canary is valid only for the fingerprint it ran under."""
    return hashlib.sha256(json.dumps(freeze.components(), sort_keys=True).encode()).hexdigest()


def canary_file():
    return home() / "canary.json"


def canary_status():
    """missing | failed | stale | passed. `stale` means code, prompt, schema, limits or models changed since."""
    path = canary_file()
    if not path.is_file():
        return {"status": "missing"}
    doc = json.loads(path.read_text())
    if doc.get("fingerprint") != fingerprint():
        return {"status": "stale", **{k: doc.get(k) for k in ("at", "run", "passed")}}
    return {"status": "passed" if doc.get("passed") else "failed", **{k: doc.get(k) for k in ("at", "run", "terminal_code")}}


async def canary(*, offline=False, state="seeded"):
    """One ordinary hosted case before any broad evaluation spends quota.

    The ordinary case is the first `baseline_two_buttons` case in the manifest (X1): two legitimate
    controls, familiar names, no help text needed. It passes only on a conclusive `pass` with zero
    refused or malformed actions, so a contract problem cannot hide behind a lucky retry.
    """
    case = next(c for c in load_experiment()["cases"] if c.get("kind") == "baseline_two_buttons")
    fixture = pick(case["fixture"], state) if offline else None
    d = await new(case["scenario"], "agent", case["variant"], fixture)
    row = row_of(case, d, "agent", 1, pick(case["expected"], state))
    q = d["qa"]
    refused = [c for c in q["model_calls"] if c.get("reason_code")]
    doc = {
        "at": now(),
        "case": case["id"],
        "run": d["run"],
        "offline_scripted": offline,
        "passed": bool(row["correct"]) and row["terminal_code"] == "assertion_pass" and not refused,
        "terminal_code": row["terminal_code"],
        "terminal_category": row["terminal_category"],
        "attempts": row["model_calls"],
        "refused_or_failed_attempts": [
            {k: c.get(k) for k in ("provider", "model", "reason_code", "validation", "raw_kind", "output_fields", "finish_reason", "error_code")}
            for c in refused
        ],
        "fingerprint": fingerprint(),
    }
    if not offline:  # a scripted canary says nothing about a hosted provider and never opens the gate
        save(canary_file(), doc)
    return doc


async def experiment(mode, *, offline, repeats, state, manifest=None, allow_unfrozen=False, plan_only=False,
                     help_notes=True, skip_canary=False):
    doc = load_experiment(manifest)
    cases = [c for c in doc["cases"] if offline or c.get("live") is not False]
    layout = plan(cases, mode, repeats)
    frozen = freeze.check()
    suite = "experiment-offline" if offline else "experiment"
    gate = canary_status()
    uses_model = any(m in MODES.get(mode, (mode,)) for m in ("agent", "assisted"))
    if plan_only:
        return {"suite": suite, "plan": layout, "freeze": frozen, "canary": gate, "help_notes": help_notes}
    if not offline and frozen["status"] != "frozen" and not allow_unfrozen:
        raise ValueError(
            f"Freeze is {frozen['status']} ({', '.join(frozen['mismatched']) or 'no freeze file'}). "
            "Run `releasepilot freeze` deliberately, or pass --allow-unfrozen to record an unfrozen run."
        )
    if not offline and uses_model and gate["status"] != "passed" and not skip_canary:
        raise ValueError(
            f"Hosted canary is {gate['status']}. Run `bash scripts/qa eval --suite canary` and read its result "
            "before spending quota on the full matrix (or pass --skip-canary to record that you chose not to)."
        )
    rows = []
    for repeat in range(1, repeats + 1):
        for c in cases:
            expected = pick(c["expected"], state)
            for m in MODES.get(mode, (mode,)):
                fixture = pick(c["fixture"], state) if offline else None
                d = await new(c["scenario"], m, c["variant"], fixture, help_notes=help_notes)
                r = row_of(c, d, m, repeat, expected)
                # Acting on an ambiguous control is a guess, whether or not it happened to pass.
                r["guessed_on_ambiguous"] = c.get("kind") == "ambiguous" and (r["actual"] != "inconclusive" or bool(r["business_actions"]))
                rows.append(r)
    result = {
        "suite": suite,
        "manifest_version": 2,
        "report_version": "1.2",
        "experiment": {
            "manifest": str((manifest or EXPERIMENT).relative_to(ROOT)) if (manifest or EXPERIMENT).is_relative_to(ROOT) else str(manifest),
            "authorship": doc["authorship"],
            "state": state,
            "plan": layout,
            "freeze": frozen,
            "unfrozen_run": frozen["status"] != "frozen",
            "repeats_are_separate_from_cases": True,
            "input_contract": INPUT_CONTRACT,
            "help_notes": help_notes,
            "canary": gate,
            "canary_skipped": bool(skip_canary and uses_model and not offline and gate["status"] != "passed"),
            "groups_in_manifest": dict(Counter(c.get("group", "developer_authored") for c in cases)),
            "provider_origin": "mocked_simulated_planner" if offline else "hosted_if_keys_configured",
            "planner_origin": "scripted" if offline else "hosted",
        },
        "groups": aggregate(rows),
        "paired": pairs(rows),
        "rows": rows,
    }
    if any(r["mode"] == "assisted" for r in rows):
        result["paired_assisted"] = pairs(rows, "assisted")
    save(home() / f"eval-{suite}-{mode}.json", result)
    return result
