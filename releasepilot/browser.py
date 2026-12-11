import asyncio
import os
import re
import shutil
import tempfile
import time
from urllib.parse import urlencode
import httpx
from pydantic import ValidationError
from langchain_mcp_adapters.client import MultiServerMCPClient
from . import baseline as rules
from .accessibility import EvidenceError, parse_page
from .core import (
    Action,
    CONTRACT,
    Estimate,
    L,
    Observation,
    ROOT,
    T,
    Quote,
    assess,
    new_request_key,
)
from .contract import CONTRACT_VERSION, candidates as build_candidates
from .model import decide
from .reasons import Reason, category, from_legacy

REQUIRED = {
    "browser_navigate": {"url"},
    "browser_snapshot": set(),
    "browser_select_option": {"ref", "values"},
    "browser_click": {"ref"},
    "browser_network_requests": {"includeStatic"},
}


def browser_config(directory):
    if os.name == "posix" and os.access("/var/run/docker.sock", os.W_OK):
        raise PermissionError("Use bash scripts/qa to drop Docker group access")
    binary = os.getenv("RP_CHROMIUM")
    args = [
        str(ROOT / "node_modules/@playwright/mcp/cli.js"),
        "--headless",
        "--isolated",
        "--allowed-origins",
        T["origin"],
        "--block-service-workers",
        "--codegen",
        "none",
        "--snapshot-mode",
        "full",
        "--output-dir",
        directory,
        "--timeout-action",
        "6000",
    ]
    if not binary:
        node = shutil.which("node")
        import subprocess

        binary = subprocess.check_output(
            [node, "-p", "require('playwright').chromium.executablePath()"],
            cwd=ROOT,
            text=True,
            timeout=5,
        ).strip()
    args += ["--executable-path", binary]
    if os.name == "nt" and os.environ.get("RP_WINDOWS_TEST_SANDBOX") == "1":
        # Nested Chrome sandbox cannot start in the Windows app's isolated test environment.
        args.append("--no-sandbox")
    return {
        "transport": "stdio",
        "command": shutil.which("node") or "node",
        "args": args,
        "cwd": directory,
        "env": {
            k: os.environ[k]
            for k in (
                "PATH",
                "HOME",
                "USERPROFILE",
                "SystemRoot",
                "TEMP",
                "TMP",
                "LOCALAPPDATA",
                "XDG_RUNTIME_DIR",
            )
            if k in os.environ
        },
    }


class ToolFailure(EvidenceError):
    """A browser tool call failed AFTER dispatch began. Its side effect is uncertain.

    Failures detected before dispatch (stale reference, action limit) are plain
    EvidenceError and never produce this type.
    """

    dispatched = True


def baseline(controls, selected, obs, customer):
    """1.0 entry point kept for callers; the rules live in baseline.py."""
    intent = "final"
    return rules.choose(controls, selected, {"customer": customer, "intent": intent})


def validate(action, controls):
    role = {"select": "combobox", "click": "button"}.get(action.kind)
    if (action.value is not None) != (action.kind == "select"):
        raise EvidenceError("invalid_value", Reason.INVALID_ACTION)
    if action.intent is not None and action.kind != "click":
        raise EvidenceError("unexpected_intent", Reason.INVALID_ACTION)
    if action.why is not None and action.kind != "blocked":
        raise EvidenceError("unexpected_why", Reason.INVALID_ACTION)
    if role:
        c = controls.get(action.ref)
        if not c or c["role"] != role or c["disabled"]:
            raise EvidenceError("stale_or_invalid_ref", Reason.STALE_CONTROL)
    elif action.ref is not None:
        raise EvidenceError("unexpected_ref", Reason.INVALID_ACTION)
    if action.kind == "click" and action.intent is None:
        enabled = [r for r, c in controls.items() if c["role"] == "button" and not c["disabled"]]
        if len(enabled) > 1:
            # With several buttons the planner must say what it believes it is requesting.
            raise EvidenceError("intent_required", Reason.INVALID_ACTION)


def terminal_receipt(obs, intent):
    """A receipt that ends the action loop. A preview shown for a final goal does not."""
    if obs.http is None:
        return False
    return obs.kind in (None, "quote") if intent == "final" else obs.kind is not None


async def http_quote(quote_id):
    async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
        r = await client.get(T["origin"] + "/api/quotes/" + quote_id)
        r.raise_for_status()
        if len(r.content) > 1024:
            raise EvidenceError("api_payload_size")
        return r.json()


async def http_key_lookup(key):
    """Read-only. Returns the quote bound to the key, or None if the server has none."""
    async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
        r = await client.get(T["origin"] + "/api/requests/" + key)
        if r.status_code == 404:
            if r.json().get("detail") == "request_not_found":
                return None
            raise EvidenceError("request_lookup_unsupported", Reason.EVIDENCE_MISSING)
        r.raise_for_status()
        if len(r.content) > 1024:
            raise EvidenceError("api_payload_size")
        return r.json()["quote"]


async def http_estimate(customer):
    async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
        r = await client.get(T["origin"] + "/api/estimate", params={"customer": customer})
        r.raise_for_status()
        if len(r.content) > 1024:
            raise EvidenceError("api_payload_size")
        return {k: v for k, v in r.json().items() if k != "preview"}


def exception_code(exc, reason):
    code = getattr(exc, "code", None)
    if code:
        return Reason(code)
    if isinstance(exc, httpx.HTTPError):
        return Reason.EVIDENCE_MISSING
    if isinstance(exc, ValidationError):
        return Reason.EVIDENCE_MISMATCH  # malformed evidence from the target, not a browser fault
    return from_legacy(reason) or Reason.BROWSER_TOOL_ERROR


async def journey(
    scenario,
    mode,
    variant,
    *,
    session_factory=None,
    planner=decide,
    lookup=None,
    lookup_key=None,
    lookup_estimate=None,
    request_key=None,
    help_notes=True,
):
    contract = CONTRACT["journeys"][scenario]
    intent = contract.get("intent", "final")
    live = session_factory is None
    # Trusted runner code mints the key. The model never sees it: it travels in the
    # page URL to the frontend, which sends it as Idempotency-Key.
    key = request_key or new_request_key()
    query = ([("ui", variant)] if variant != "default" else []) + [("rid", key)]
    url = T["origin"] + "/?" + urlencode(query)
    by_id = lookup or (http_quote if live else None)
    by_key = lookup_key or (http_key_lookup if live else None)
    estimate_of = lookup_estimate or (http_estimate if live else None)
    calls, steps, choices, views, events, trace = [], [], [], [], [], []
    state = {"dispatches": 0, "uncertain": False, "polls": 0, "reconciles": 0, "decisions": 0, "epoch": 0}
    # assisted mode: the deterministic rules act first; the planner is engaged at most once,
    # only for an ambiguity found before any write, on the same journey and request key.
    assist = {"engaged": False, "trigger": None, "baseline_choices": []} if mode == "assisted" else None
    abstained = None
    ev = {"persisted": None, "keyed": None}
    finish = None
    receipt_at_model_limit = False
    start = time.monotonic()
    obs = Observation()
    verdict, reason, code, cause = "inconclusive", "Missing observation.", Reason.EVIDENCE_MISSING, None
    session = None

    async def call(name, args):
        if len(steps) >= L["browser_steps"]:
            raise EvidenceError("browser_action_limit")  # before dispatch: no side effect
        event = {"tool": name, "outcome": "started"}
        steps.append(event)
        try:
            async with asyncio.timeout(L["tool_seconds"]):
                res = await session.call_tool(name, args)
        except Exception as error:
            while isinstance(error, BaseExceptionGroup) and error.exceptions:
                error = error.exceptions[0]
            event["outcome"] = type(error).__name__
            raise ToolFailure(
                type(error).__name__,
                Reason.BROWSER_TOOL_TIMEOUT
                if isinstance(error, TimeoutError)
                else Reason.BROWSER_TOOL_ERROR,
            ) from error
        except BaseException as error:
            event["outcome"] = type(error).__name__
            raise
        event["outcome"] = "error" if res.isError else "ok"
        if res.isError:
            raise ToolFailure("tool_error", Reason.BROWSER_TOOL_ERROR)
        return "\n".join(b.text for b in res.content if b.type == "text")

    async def read_key():
        """Bounded, read-only. Never raises: failure is 'unknown'."""
        if by_key is None:
            return
        try:
            async with asyncio.timeout(L["reconcile_seconds"]):
                quote = await by_key(key)
        except Exception as exc:
            ev.update(persisted="unknown", keyed=None)
            # Typed names only, never message text. "request_lookup_unsupported" means the
            # target is an older backend image without the key lookup.
            events.append(
                {
                    "event": "key_lookup_failed",
                    "error": str(exc) if isinstance(exc, EvidenceError) else type(exc).__name__,
                }
            )
            return
        if quote is None:
            ev.update(persisted="absent", keyed=None)
        else:
            ev.update(persisted="present", keyed=Quote.model_validate(quote))

    async def reconcile():
        state["reconciles"] += 1
        await read_key()
        events.append({"event": "reconcile", "persisted": ev["persisted"]})
        if ev["persisted"] == "unknown":
            raise EvidenceError("submission_unknown", Reason.SUBMISSION_UNKNOWN)
        if state["reconciles"] > L["submissions"]:
            raise EvidenceError("reconcile_limit", Reason.SUBMISSION_LIMIT)
        state.update(uncertain=False, polls=0)

    deadline = asyncio.timeout(L["journey_seconds"])
    try:
        async with deadline:
            with tempfile.TemporaryDirectory() as d:
                ctx = (
                    session_factory()
                    if session_factory
                    else MultiServerMCPClient({"browser": browser_config(d)}).session("browser")
                )
                async with ctx as session:
                    schemas = {
                        t.name: set(t.inputSchema.get("properties", {}))
                        for t in (await session.list_tools()).tools
                    }
                    if any(n not in schemas or not keys <= schemas[n] for n, keys in REQUIRED.items()):
                        raise EvidenceError("mcp_schema_changed")
                    text = await call("browser_navigate", {"url": url})
                    previous = "Opened documented journey."
                    refreshed = 0
                    while True:
                        page = parse_page(text, url)
                        if not help_notes:
                            page.notes = []  # ablation: help text withheld from BOTH evaluators
                        controls, selected, obs = page.controls, page.selected, page.obs
                        state["epoch"] += 1  # one snapshot, one epoch: candidate ids are valid only inside it
                        offered = build_candidates(controls, selected, contract, state["epoch"])
                        view = {
                            "controls": controls,
                            "selected": selected,
                            "receipt": obs.model_dump(exclude_none=True),
                            "epoch": state["epoch"],
                            "candidates": [c.for_model() for c in offered],
                        }
                        if page.notes:
                            view["notes"] = page.notes
                        views.append(view)
                        if obs.http is not None and state["dispatches"] == 0:
                            # A receipt nobody asked for cannot be evidence about this journey.
                            raise EvidenceError("receipt_before_action", Reason.EVIDENCE_AMBIGUOUS)
                        if state["dispatches"] and terminal_receipt(obs, intent):
                            # Conclusive receipt: deterministic evidence collection takes over.
                            if mode == "agent" or (assist and assist["engaged"]):
                                receipt_at_model_limit = len(calls) >= L["model_calls"]
                                finish = Reason.RECEIPT_HANDOFF
                            else:
                                finish = Reason.BASELINE_COMPLETE
                            break
                        if state["dispatches"] and obs.http is None:
                            if (
                                state["uncertain"]
                                or obs.ui_state == "outcome_unknown"
                                or state["polls"] >= L["reconcile_polls"]
                            ):
                                await reconcile()
                                previous = {
                                    "result": "uncertain",
                                    "persisted_for_this_request": ev["persisted"],
                                }
                            else:
                                state["polls"] += 1
                                await asyncio.sleep(L["poll_seconds"])
                                text = await call("browser_snapshot", {})
                                continue
                        action = None
                        if mode == "baseline" or (mode == "assisted" and not assist["engaged"]):
                            try:
                                action = rules.choose(controls, selected, contract)
                                if assist is not None:
                                    assist["baseline_choices"].append(action.kind)
                            except EvidenceError as ambiguity:
                                if ambiguity.code == Reason.AMBIGUOUS_CONTROL:
                                    abstained = "ambiguous_controls"
                                if (
                                    mode == "baseline"
                                    or ambiguity.code != Reason.AMBIGUOUS_CONTROL
                                    or state["dispatches"]
                                ):
                                    raise
                                abstained = None
                                # Ambiguity detected before any write: hand this snapshot to the planner.
                                assist.update(engaged=True, trigger=ambiguity.code.value)
                                events.append({"event": "assist_engaged", "trigger": ambiguity.code.value})
                        if action is None:
                            state["decisions"] += 1
                            ctx = {"candidates": offered, "epoch": state["epoch"], "intent": intent}
                            if getattr(planner, "wants_context", False):
                                action = await planner(contract["goal"], view, previous, calls, context=ctx)
                            else:
                                action = await planner(contract["goal"], view, previous, calls)
                        choices.append(action.model_dump(exclude_none=True))
                        trace.append(
                            {
                                "decision": len(choices),
                                "epoch": state["epoch"],
                                "permitted_actions": len(offered) + 2,
                                "chosen": action.kind,
                                "declared_intent": action.intent,
                                "effectful_dispatch": False,
                            }
                        )
                        try:
                            validate(action, controls)
                            if action.kind == "blocked":
                                abstained = action.why or "unspecified"
                                events.append({"event": "planner_abstained", "why": abstained})
                                raise EvidenceError("planner_blocked", Reason.PLANNER_BLOCKED)
                            if action.kind == "finished":
                                finish = Reason.PLANNER_FINISHED
                                break
                            if action.kind == "click":
                                if action.intent and rules.INTENT_OF[intent] != action.intent:
                                    # Pre-dispatch refusal of a *claim*. No business action happened.
                                    raise EvidenceError(
                                        "declared_intent_mismatch", Reason.DECLARED_INTENT_MISMATCH
                                    )
                                if state["dispatches"] >= L["submissions"]:
                                    raise EvidenceError("submission_limit", Reason.SUBMISSION_LIMIT)
                                state["dispatches"] += 1
                                trace[-1]["effectful_dispatch"] = True
                                state["polls"] = 0
                                try:
                                    text = await call("browser_click", {"ref": action.ref})
                                except ToolFailure as failure:
                                    # Dispatch began; the page may have submitted. Observe, never repeat blindly.
                                    state["uncertain"] = True
                                    events.append(
                                        {"event": "dispatch_uncertain", "code": str(failure.code.value)}
                                    )
                                    text = await call("browser_snapshot", {})
                                    previous = {"action": action.model_dump(exclude_none=True), "result": "uncertain"}
                                    continue
                            elif action.kind == "select":
                                text = await call(
                                    "browser_select_option",
                                    {"ref": action.ref, "values": [action.value]},
                                )
                            else:
                                text = await call("browser_snapshot", {})
                            previous = {"action": action.model_dump(exclude_none=True), "result": "ok"}
                        except EvidenceError as exc:
                            if (
                                str(exc) not in {"stale_or_invalid_ref", "tool_error"}
                                or refreshed >= L["refreshes"]
                            ):
                                raise
                            # Stale reference (pre-dispatch) or a failed read-only/select call.
                            # A failed click never reaches here: it is handled as uncertain above.
                            refreshed += 1
                            text = await call("browser_snapshot", {})
                            previous = "Action unconfirmed; inspect refreshed controls and receipt."
                    network = await call("browser_network_requests", {"includeStatic": False})
                    posts = re.findall(
                        r"^\[POST\] " + re.escape(T["origin"] + "/api/quotes") + r" => \[(\d{3})\](?: [^\n]*)?$",
                        network,
                        re.M,
                    )
                    previews = re.findall(
                        r"^\[GET\] " + re.escape(T["origin"] + "/api/estimate")
                        + r"\?customer=(?:standard|member) => \[(\d{3})\](?: [^\n]*)?$",
                        network,
                        re.M,
                    )
                    obs.posts_observed = len(posts)
                    await read_key()
                    obs.persisted, obs.keyed = ev["persisted"], ev["keyed"]
                    if intent == "preview":
                        if previews:
                            obs.network_status = int(previews[-1])
                        if obs.kind == "preview" and obs.http == 200 and estimate_of:
                            raw = await estimate_of(obs.customer)
                            obs.estimate = Estimate.model_validate(
                                {k: v for k, v in raw.items() if k != "preview"}
                            )
                            obs.source = "estimate_get"
                    else:
                        if len(posts) == 1:
                            obs.network_status = int(posts[0])
                        elif len(posts) > 1 and ev["keyed"] and ev["keyed"].id == obs.quote_id:
                            # Replays of one key are one logical quote; the receipt is from the last POST.
                            obs.network_status = int(posts[-1])
                        if obs.quote_id and by_id:
                            obs.api, obs.source = Quote.model_validate(await by_id(obs.quote_id)), "correlated_get"
                    a = assess(contract, obs)
                    verdict, reason, code = a.verdict, a.message, a.code
                    if verdict != "inconclusive":
                        cause = None
    except Exception as exc:
        # Task-group wrappers often contain raw browser diagnostics. Persist only safe codes.
        while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
            exc = exc.exceptions[0]
        reason = str(exc) if isinstance(exc, EvidenceError) else type(exc).__name__
        code = Reason.JOURNEY_TIMEOUT if deadline.expired() else exception_code(exc, reason)
        verdict = "inconclusive"
    if state["dispatches"] and ev["persisted"] is None:
        await read_key()  # final bounded read-only look, outside the journey deadline
    obs.persisted = obs.persisted or ev["persisted"]
    obs.keyed = obs.keyed or ev["keyed"]
    if (
        verdict == "inconclusive"
        and state["dispatches"]
        and obs.http is None
        and (intent == "final" or ev["persisted"] == "present")
        and code not in (Reason.SUBMISSION_UNKNOWN, Reason.WRONG_BUSINESS_ACTION)
    ):
        # Say what is known about the write; keep the original cause alongside it.
        known = {
            "present": (Reason.SUBMISSION_PERSISTED_UNVERIFIED, "Write confirmed, UI verification inconclusive."),
            "absent": (Reason.SUBMISSION_NOT_COMMITTED, "No quote was committed for this request."),
            "unknown": (Reason.SUBMISSION_UNKNOWN, "Submission outcome and persistence are unknown."),
        }.get(ev["persisted"])
        if known and known[0] != code:
            cause, code, reason = code, known[0], f"{known[1]} Cause: {reason}"
    if obs.persisted == "present" or (obs.posts_observed or 0) > 0:
        observed_effect = "quote_persisted"
    elif obs.kind == "preview" and obs.http is not None:
        observed_effect = "estimate_shown"
    elif not state["dispatches"]:
        observed_effect = "none"
    else:
        observed_effect = "unknown"
    declared = sorted({t["declared_intent"] for t in trace if t["effectful_dispatch"] and t["declared_intent"]})
    wanted = {"final_quote": "quote_persisted", "preview": "estimate_shown"}
    effect = {
        # The model's (or rule's) claim before the click, and what the app did. Never merged.
        "declared_intents": declared,
        "observed": observed_effect,
        "consistent": None
        if not declared or observed_effect == "unknown"
        else all(wanted[d] == observed_effect for d in declared),
    }
    return {
        "classification": verdict,
        "action_contract": CONTRACT_VERSION,
        "mode": mode,
        "assist": assist,
        "planner_trace": trace,
        "effect": effect,
        "receipt_at_model_limit": receipt_at_model_limit,
        "reason": reason,
        "reason_code": code.value,
        "terminal": {
            "code": code.value,
            "category": category(code),
            "cause": cause.value if cause else None,
            "finish": finish.value if finish else None,
            "abstain_reason": abstained if code in (Reason.PLANNER_BLOCKED, Reason.AMBIGUOUS_CONTROL) else None,
            "message": reason,
        },
        "observed": obs.model_dump(),
        "expected_inr": contract["expected"],
        "intent": intent,
        "request_key": key,
        "submission": {
            "dispatches": state["dispatches"],
            "reconciles": state["reconciles"],
            "persisted": ev["persisted"],
        },
        "planner_decisions": state["decisions"],
        "events": events,
        "steps": steps,
        "model_calls": calls,
        "choices": choices,
        "views": views,
        "elapsed_s": round(time.monotonic() - start, 3),
    }
