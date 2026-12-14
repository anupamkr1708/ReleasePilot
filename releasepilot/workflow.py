import asyncio
import json
import time
import uuid
from datetime import datetime
from typing import TypedDict
from filelock import FileLock
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import StateGraph, START, END
from langgraph.types import Command, interrupt
from . import browser, eligibility, ledger, opsclient, outcomes, repair, replay
from .core import (
    BUG,
    CONTRACT,
    PRICE,
    IncidentPayload,
    atomic,
    digest,
    folder,
    home,
    now,
    run_id,
    save,
    target_version,
)


class State(TypedDict, total=False):
    run: str
    scenario: str
    variant: str
    mode: str
    origin: str
    case: str
    started: str
    release: str
    qa: dict
    incident: dict | None
    evidence: dict
    diagnosis: dict
    proposal: dict | None
    approval: str
    remediation: dict
    verification: dict
    verifications: list
    planner_origin: str | None
    help_notes: bool
    customer_health: str
    proposed_at: str
    report_schema: int
    recovery: str


def report(s):
    path = folder(s["run"])
    doc = {
        **s,
        "thread_id": s["run"],
        "contract_version": CONTRACT["version"],
        "updated": now(),
        "model_origin": "mocked_provider"
        if s["origin"] == "fixture_replay" and s["mode"] in ("agent", "assisted")
        else ("hosted" if s["mode"] in ("agent", "assisted") else None),
        # 1.2: say plainly what answered for the planner. A scripted planner replays
        # validation and state transitions; it is never a statement about a hosted model.
        "planner_origin": "scripted"
        if s["origin"] == "fixture_replay" and s["mode"] in ("agent", "assisted")
        else {"agent": "hosted", "assisted": "hosted_on_ambiguity"}.get(s["mode"]),
    }
    # Publication has its own durable file so graph replay cannot overwrite it.
    pub = path / "publication.json"
    if s.get("proposal"):
        record = ledger.get(s["run"])
        doc["action_record"] = {
            k: record[k]
            for k in ("decision", "decided_at", "expires", "phase", "result", "dispatches")
        }
    doc["publication"] = (
        json.loads(pub.read_text()) if pub.exists() else {"status": "disabled"}
    )
    doc["timings"] = timings(doc)
    doc["summary"] = outcomes.summary(doc)
    save(path / "report.json", doc)
    return doc


def timings(doc):
    """Only durations that were actually measured. Operator wait is proposal -> decision recorded."""
    t = {}
    if doc.get("qa", {}).get("elapsed_s") is not None:
        t["qa_elapsed_s"] = doc["qa"]["elapsed_s"]
    decided = (doc.get("action_record") or {}).get("decided_at")
    if decided and doc.get("proposed_at"):
        gap = datetime.fromisoformat(decided) - datetime.fromisoformat(doc["proposed_at"])
        t["operator_wait_s"] = round(gap.total_seconds(), 3)
        t["operator_wait_basis"] = "proposal_created_to_decision_recorded"
    if doc.get("remediation", {}).get("elapsed_s") is not None:
        t["remediation_elapsed_s"] = doc["remediation"]["elapsed_s"]
    spent = [v["elapsed_s"] for v in doc.get("verifications", []) if v.get("elapsed_s") is not None]
    if spent:
        t["verification_elapsed_s"] = round(sum(spent), 3)
    return t


def verification_case(s):
    """Fixture case for the next verification attempt (replay only)."""
    data = replay.DATA[s["case"]]
    sequence = data.get("verify_sequence")
    if sequence:
        return sequence[min(len(s.get("verifications", [])), len(sequence) - 1)]
    return "fixed" if s["scenario"] == "member" else "clean"


async def exercise(s, verify=False, mode=None):
    """Run the journey. `mode` overrides the recorded mode for a verification only."""
    mode = mode or s["mode"]
    if s["origin"] == "live":
        return await browser.journey(s["scenario"], mode, s["variant"], help_notes=s.get("help_notes", True))
    case = s["case"]
    if verify and s.get("remediation", {}).get("result") in (
        "started",
        "applied",
        "already_running",
        "already_corrected",
        "unconfirmed",
        "unconfirmed_previous_attempt",
    ):
        case = verification_case(s)
    return await replay.run(s["scenario"], mode, s["variant"], case, help_notes=s.get("help_notes", True))


async def qa(s):
    return {"qa": await exercise(s)}


def reporter(s):
    q = s["qa"]
    incident = None
    if q["classification"] in ("functional_regression", "failed_request"):
        incident = IncidentPayload(
            run_id=s["run"],
            scenario=s["scenario"],
            contract_version=CONTRACT["version"],
            target_release=s["release"],
            classification=q["classification"],
            expected_inr=q["expected_inr"],
            observed=q["observed"],
            evidence_ids=["QA/receipt", "QA/network"]
            + (["QA/quote"] if q["observed"]["api"] else [])
            + (["QA/estimate"] if q["observed"].get("estimate") else []),
        ).model_dump()
    update = {"incident": incident}
    report({**s, **update})
    return update


async def collect(s):
    evidence = {}
    if s["origin"] == "fixture_replay":
        data = replay.DATA[s["case"]]
        evidence = {
            "OPS/service": {
                "project": "releasepilot",
                "service": "backend",
                "id": replay.CID,
                "state": data.get("state", "running"),
                "oom": data.get("oom", False),
                "operator_stop": data.get("operator_stop", False),
                "finished": "fixture_epoch",
            },
            "OPS/health": {"ready": data.get("state") != "exited"},
            "OPS/logs": {"events": []},
            "SRC/display": {
                "seed_matches": True,
                "constant_line": 2,
                "target_release": s["release"],
                "path": "target-app/frontend/price.js",
            },
        }
    else:
        evidence["OPS/health"] = await opsclient.health()
        evidence["QA/served_display"] = await opsclient.served_display()
        for ref, name in [
            ("OPS/service", "inspect_target_service"),
            ("OPS/logs", "get_target_logs"),
            ("SRC/display", "read_display_source"),
        ]:
            try:
                evidence[ref] = await opsclient.rpc(name)
            except Exception:
                evidence[ref] = {"unavailable": True}
    return {"evidence": evidence}


def analyse(s):
    e = s["evidence"]
    svc = e["OPS/service"]
    src = e["SRC/display"]
    q = s["qa"]
    o = q["observed"]
    i = dict(s["incident"])
    p = None
    summary = "Root cause unconfirmed. Inspect the correlated quote, service state and deployed source."
    refs = list(i["evidence_ids"])
    if q["classification"] == "failed_request" and svc.get("state") == "exited":
        i["classification"] = "service_unavailable"
        refs += ["OPS/service", "OPS/health"]
        cause = (
            "engine records an OOM kill"
            if svc["oom"]
            else "operator stop recorded for this exit"
            if svc["operator_stop"]
            else "exit cause unconfirmed"
        )
        summary = f"Backend exited; {cause}."
        p = {
            "action": "start_backend",
            "target_id": svc["id"],
            "finished": svc["finished"],
            "project": svc["project"],
            "service": svc["service"],
        }
    elif (
        q["classification"] == "functional_regression"
        and o["api"]
        and o["api"]["amount"] == q["expected_inr"]
        and o["displayed"] != q["expected_inr"]
        and src.get("seed_matches")
        and src.get("constant_line")
        and src.get("target_release") == s["release"]
        and (
            s["origin"] == "fixture_replay"
            or src.get("sha256") == e["QA/served_display"].get("sha256")
        )
    ):
        refs += ["SRC/display"]
        if s["origin"] == "live":
            refs.append("QA/served_display")
        summary = f"The display returns a constant at {src['path']} line {src['constant_line']}. The correlated API amount satisfies the contract."
        atomic(folder(s["run"]) / "display.diff", repair.patch())
        p = {
            "action": "apply_display",
            "target_id": s["release"],
            "diff_sha256": digest(repair.patch()),
        }
    if p:
        p.update(origin=s["origin"], run=s["run"])
        ledger.propose(s["run"], p)
    i["evidence_ids"] = refs
    update = {
        "incident": i,
        "diagnosis": {"summary": summary, "evidence_ids": refs},
        "proposal": p,
        "approval": "pending" if p else "not_requested",
        "recovery": "awaiting_approval" if p else "unresolved",
        "proposed_at": now(),
    }
    doc = report({**s, **update})
    if p:
        keep_original(s["run"], doc)
    return update


def keep_original(rid, doc):
    """Freeze the report as it stood when the proposal was made, before any decision.

    Written once and never replaced: report.json moves on (approval, remediation,
    verification), report.pre-approval.json is what the operator was shown. The diff
    (apply_display) is already beside it as display.diff and is hashed in the proposal.
    """
    path = folder(rid) / "report.pre-approval.json"
    if not path.exists():
        save(path, {**doc, "frozen_at": now(), "frozen_before": "operator_decision"})


def gate(s):
    answer = interrupt({"run": s["run"], "proposal": s["proposal"]})
    decision = ledger.get(s["run"])["decision"]
    if decision not in ("approved", "rejected") or answer != decision:
        raise ValueError("Missing matching operator intent")
    return {
        "approval": decision,
        "recovery": "rejected" if decision == "rejected" else "approved",
    }


async def execute(s):
    p = s["proposal"]
    began = time.monotonic()
    prior = s.get("remediation") or {}
    reply_lost, ready = False, None
    try:
        if s["origin"] == "fixture_replay":
            data = replay.DATA[s["case"]]
            phase = ledger.claim(s["run"], p)
            if phase == "done":
                result = ledger.get(s["run"])["result"]
            elif data.get("target_changed"):
                result = ledger.finish(s["run"], "target_changed")
            elif phase == "reconcile":
                # 1.3: a claim without a result means an earlier process died after committing the
                # claim. Like the live broker (devops.start), the replay double must not write and
                # must not report success: what ran cannot be established.
                result = ledger.finish(s["run"], "unconfirmed_previous_attempt")
            elif data.get("engine_reply_lost") and phase == "execute":
                # The command was dispatched but its reply never arrived. Reconcile read-only:
                # the stopped target is unchanged, so what ran cannot be established.
                reply_lost = True
                ledger.claim(s["run"], p)  # second look sees the claim and must not write
                result = ledger.finish(s["run"], "unconfirmed_previous_attempt")
            else:
                result = ledger.finish(
                    s["run"], "started" if p["action"] == "start_backend" else "applied"
                )
        elif p["action"] == "apply_display":
            result = repair.apply_reviewed(s["run"])
        else:
            result = (
                await opsclient.rpc(
                    "start_approved_target_service", {"run_id": s["run"]}
                )
            )["result"]
    except Exception as exc:
        # Preserve the claimed state on lost replies. A resume can reconcile the identity.
        if p["action"] == "start_backend" and s["origin"] == "live":
            reply_lost = True
            try:
                result = (
                    await opsclient.rpc(
                        "start_approved_target_service", {"run_id": s["run"]}
                    )
                )["result"]
            except Exception:
                result = "unconfirmed"
        else:
            result = type(exc).__name__
    if s["origin"] == "live" and p["action"] == "start_backend" and result in (
        "started",
        "already_running",
    ):
        try:
            ready = await opsclient.readiness()
        except Exception:
            ready = None
    outcome = outcomes.action_outcome(
        result, reply_lost=reply_lost, prior=prior.get("outcome")
    )
    if p["action"] == "apply_display":
        readiness = "not_applicable"
    elif s["origin"] == "fixture_replay":
        readiness = "not_applicable" if result not in ("started", "already_running") else "ready"
        ready = True if readiness == "ready" else None
    else:
        readiness = {True: "ready", False: "not_ready", None: "unknown"}[ready]
    record = {
        "result": result,
        "ready": ready,
        "outcome": outcome,
        "readiness": readiness,
        "attributed": outcome == outcomes.SUCCEEDED,
        "reply_lost": reply_lost,
        "elapsed_s": round(time.monotonic() - began, 3),
    }
    if prior:
        record["earlier_attempts"] = prior.get("earlier_attempts", []) + [
            {k: prior.get(k) for k in ("result", "outcome", "reply_lost")}
        ]
    return {"remediation": record}


def diagnostics(q):
    """Per-attempt planner/browser diagnostics kept next to each verification attempt.

    Field names, codes, counts and typed outcomes only (the sources are already sanitized).
    The latest full record still replaces `verification`; these survive in the history.
    """
    return {
        "terminal": q.get("terminal"),
        "submission": q.get("submission"),
        "effect": q.get("effect"),
        "planner_trace": q.get("planner_trace"),
        "model_calls": q.get("model_calls"),
        "choices": q.get("choices"),
        "events": q.get("events"),
        "assist": q.get("assist"),
    }


async def verify(s, verifier=None):
    """Rerun the original journey. Never raises: a failed verifier is an inconclusive one.

    verifier=None keeps the run's original mode. verifier="baseline" is the explicit,
    opt-in deterministic override: same scenario and variant, same contract, no model.
    It touches only the browser path; no engine call is made from here.
    """
    began = time.monotonic()
    history = list(s.get("verifications", []))
    used = "baseline" if verifier == "baseline" else s.get("mode")
    try:
        # `mode` is passed only for the explicit override, so the default call is exactly the 1.1 call.
        q = await (exercise(s, True, mode="baseline") if verifier == "baseline" else exercise(s, True))
        q["target_release"] = (
            target_version() if s["origin"] == "live" else "synthetic-verification"
        )
    except Exception as exc:
        q = {
            "classification": "inconclusive",
            "reason": type(exc).__name__,
            "reason_code": "verification_error",
            "observed": {},
            "elapsed_s": round(time.monotonic() - began, 3),
        }
    outcome = outcomes.verification_outcome(q["classification"])
    history.append(
        {
            "attempt": len(history) + 1,
            "at": now(),
            "kind": "post_remediation" if not history else "retry",
            "classification": q["classification"],
            "outcome": outcome,
            "reason": q.get("reason"),
            "reason_code": q.get("reason_code"),
            "elapsed_s": q.get("elapsed_s"),
            "observed": q.get("observed"),
            "request_key": q.get("request_key"),
            # 1.2: which mode verified, what the original run used, and the contract it ran under.
            "mode": used,
            "original_mode": s.get("mode"),
            "verifier": "baseline_override" if verifier == "baseline" else "original_mode",
            "contract_version": CONTRACT["version"],
            "diagnostics": diagnostics(q),
        }
    )
    rem = s["remediation"]
    action = rem.get("outcome") or outcomes.action_outcome(rem["result"])
    return {
        "verification": q,
        "verifications": history,
        "customer_health": outcomes.customer_health(outcome),
        "recovery": outcomes.derive(s.get("approval", "approved"), action, outcome),
    }


def _read_report(rid):
    """(parsed report or None, None | 'missing' | 'malformed'). Never raises."""
    path = folder(rid) / "report.json"
    if not path.is_file():
        return None, "missing"
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError):
        return None, "malformed"
    return (doc, None) if isinstance(doc, dict) else (None, "malformed")


def _assess(rid, state):
    """The single eligibility decision, from the graph state plus the ledger and report records."""
    doc, err = _read_report(rid)
    return eligibility.evaluate(rid, state.values, bool(state.next), ledger.peek(rid), doc, err)


async def check(rid):
    """Read-only eligibility for a verification-only retry. No browser, no engine, no writes."""
    try:
        rid = run_id(rid)
    except ValueError:
        return eligibility.Eligibility(False, eligibility.MALFORMED_RUN_ID, "the run id is not a canonical UUID", None)
    if not (home() / "checkpoints.sqlite").is_file():
        return eligibility.Eligibility(False, eligibility.UNKNOWN_RUN, "no durable state exists for this run", rid)
    cfg = {"configurable": {"thread_id": rid}}
    try:
        with FileLock(str(home() / ("graph-" + rid + ".lock")), timeout=3):
            async with AsyncSqliteSaver.from_conn_string(str(home() / "checkpoints.sqlite")) as saver:
                state = await build(saver).aget_state(cfg)
                return _assess(rid, state)
    except TimeoutError:
        return eligibility.Eligibility(False, eligibility.BUSY, "another process holds this run", rid)


async def reverify(rid, verifier=None):
    """Verification only. No approval, no engine write, no repeated remediation.

    Safe to repeat: each call appends one attempt. It can resolve an inconclusive
    verification, or record present customer health after an unconfirmed action
    without ever claiming which action caused it. Eligibility is decided by
    `eligibility.evaluate`, the same code `verify --check` and the acceptance script use;
    an ineligible run raises `eligibility.Ineligible` before anything is written.
    """
    try:
        rid = run_id(rid)
    except ValueError:
        raise eligibility.Ineligible(await check(rid)) from None
    cfg = {"configurable": {"thread_id": rid}}
    if not (home() / "checkpoints.sqlite").is_file():
        raise eligibility.Ineligible(await check(rid))
    with FileLock(str(home() / ("graph-" + rid + ".lock")), timeout=3):
        async with AsyncSqliteSaver.from_conn_string(
            str(home() / "checkpoints.sqlite")
        ) as saver:
            graph = build(saver)
            state = await graph.aget_state(cfg)
            decision = _assess(rid, state)
            if not decision.eligible:
                raise eligibility.Ineligible(decision)
            values = state.values
            legacy = values.get("report_schema", 1) < 2
            if legacy:
                # Explicit, visible upgrade: typed remediation fields are derived once and marked.
                rem = values["remediation"]
                values = {
                    **values,
                    "report_schema": 2,
                    "remediation": {
                        **rem,
                        "outcome": outcomes.action_outcome(rem["result"]),
                        "derived_from_legacy": True,
                    },
                }
            update = await verify(values, verifier)
            if legacy:
                update = {**update, "report_schema": 2, "remediation": values["remediation"]}
            await graph.aupdate_state(cfg, update, as_node="final")
            return report({**values, **update})


def final(s):
    report(s)
    return {}


def build(saver):
    g = StateGraph(State)
    for name, fn in [
        ("browser_qa", qa),
        ("report", reporter),
        ("collect", collect),
        ("analyse", analyse),
        ("gate", gate),
        ("execute", execute),
        ("verify", verify),
        ("final", final),
    ]:
        g.add_node(name, fn)
    g.add_edge(START, "browser_qa")
    g.add_edge("browser_qa", "report")
    g.add_conditional_edges("report", lambda s: "collect" if s["incident"] else "final")
    g.add_edge("collect", "analyse")
    g.add_conditional_edges("analyse", lambda s: "gate" if s["proposal"] else "final")
    g.add_conditional_edges(
        "gate", lambda s: "execute" if s["approval"] == "approved" else "final"
    )
    g.add_edge("execute", "verify")
    g.add_edge("verify", "final")
    g.add_edge("final", END)
    return g.compile(checkpointer=saver)


async def invoke(rid, input_, decision=None):
    cfg = {"configurable": {"thread_id": run_id(rid)}}
    with FileLock(str(home() / ("graph-" + rid + ".lock")), timeout=3):
        async with AsyncSqliteSaver.from_conn_string(
            str(home() / "checkpoints.sqlite")
        ) as saver:
            graph = build(saver)
            if input_ is None:
                state = await graph.aget_state(cfg)
                if not state.values:
                    raise ValueError("Unknown run")
                if decision:
                    ledger.decide(rid, decision)
                if not state.next:
                    if (
                        state.values.get("remediation", {}).get("result")
                        == "unconfirmed"
                        and state.values.get("approval") == "approved"
                    ):
                        await graph.aupdate_state(
                            cfg, {"approval": "approved"}, as_node="gate"
                        )
                    else:
                        return report(state.values)
                if any(t.interrupts for t in state.tasks):
                    intent = ledger.get(rid)["decision"]
                    if not intent:
                        return report(state.values)
                    input_ = Command(resume=intent)
            await graph.ainvoke(input_, cfg, durability="sync")
            return report((await graph.aget_state(cfg)).values)


async def new(scenario, mode="baseline", variant="default", case=None, help_notes=True):
    rid = str(uuid.uuid4())
    s = {
        "run": rid,
        "scenario": scenario,
        "variant": variant,
        "mode": mode,
        "case": case,
        "origin": "fixture_replay" if case else "live",
        "started": now(),
        "release": "synthetic-v1" if case else target_version(),
        "approval": "not_requested",
        "recovery": "not_requested",
        "report_schema": 2,
        "help_notes": help_notes,
    }
    folder(rid).mkdir(parents=True)
    save(folder(rid) / "request.json", s)
    return await invoke(rid, s)
