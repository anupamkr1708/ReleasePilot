"""Hosted planner: one logical decision, bounded provider attempts, safe diagnostics.

Retry ownership: the workflow owns the attempt budget (L["model_calls"]) and the
journey deadline. SDK-level retries are disabled so one recorded attempt is one SDK
dispatch. For the pinned langchain-google-genai 4.5.4 / google-genai 3.7.0,
max_retries=1 means a single request (tenacity stop_after_attempt(1)); 0 would
re-enable the SDK default of five. langchain-groq 1.2.1 max_retries=0 disables
retries. tests/test_accounting.py asserts these on the constructed clients.

1.2 boundary (contract rp.action.v2, see contract.py). A provider is asked for the
three-field ``Pick``. Every failure is classified into exactly one of:

    provider_timeout / provider_unavailable   transport; carries a safe error_code
    provider_missing_output                   nothing parsed and no tool arguments / JSON came back
    provider_schema_invalid                   something came back and failed the wire schema
    unknown_candidate / stale_candidate       the id was never offered / was offered for an earlier snapshot
    incompatible_fields                       a click that did not declare its effect
    declared_intent_mismatch                  the declared effect is not what the goal needs
    planner_budget_exhausted                  no attempt left

The first two groups are about the provider; the rest are pre-dispatch refusals of a
choice. At most ONE correction attempt follows a refusal that the trace supports
(CORRECTABLE). It is a normal attempt: it counts against L["model_calls"], runs inside
the journey deadline, and a second refusal ends the decision. Diagnostics stored on
each attempt are field NAMES, enum codes, counts and a bounded finish reason. Raw
provider payloads, message text, prompts, headers and keys are never stored.
"""
import asyncio
import json
import os
import re
import time
from pydantic import ValidationError
from .accessibility import EvidenceError
from .contract import CONTRACT_VERSION, WIRE_FIELDS, Pick, Rejection, field_names, resolve
from .core import CFG, L
from .prompt import messages
from .reasons import CORRECTABLE, Reason

SDK_MAX_RETRIES = {"gemini": 1, "groq": 0}
PROVIDER_LEVEL = frozenset(
    {
        Reason.PROVIDER_TIMEOUT.value,
        Reason.PROVIDER_UNAVAILABLE.value,
        Reason.PROVIDER_MISSING_OUTPUT.value,
        Reason.PROVIDER_SCHEMA_INVALID.value,
    }
)
FINISH = re.compile(r"^[A-Za-z_]{1,32}$")


def _gemini_sampling(model):
    """Pass temperature=0 unless the pinned adapter would discard it with a warning."""
    try:
        from langchain_google_genai.chat_models import (
            _uses_fixed_sampling_and_disallows_prefill as discards,
        )

        return {} if discards(model) else {"temperature": 0}
    except Exception:
        return {"temperature": 0}


def client(name):
    if name == "gemini":
        from langchain_google_genai import ChatGoogleGenerativeAI

        return ChatGoogleGenerativeAI(
            model=CFG["models"][name],
            api_key=os.environ["GEMINI_API_KEY"],
            max_retries=SDK_MAX_RETRIES[name],
            **_gemini_sampling(CFG["models"][name]),
        )
    from langchain_groq import ChatGroq

    return ChatGroq(
        model=CFG["models"][name],
        api_key=os.environ["GROQ_API_KEY"],
        max_retries=SDK_MAX_RETRIES[name],
        temperature=0,
    )


def error_code(exc):
    """A safe, bounded code for a provider exception: HTTP status if the SDK exposes one, else the type name."""
    for attr in ("status_code", "code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int) and not isinstance(value, bool) and 100 <= value <= 599:
            return str(value)
    return type(exc).__name__[:40]


def failure_code(exc):
    if isinstance(exc, (ValidationError, json.JSONDecodeError)) or type(exc).__name__ == "OutputParserException":
        return Reason.PROVIDER_SCHEMA_INVALID
    if isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower():
        return Reason.PROVIDER_TIMEOUT
    return Reason.PROVIDER_UNAVAILABLE


def _int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def shape_of(raw):
    """What kind of thing came back, as names and counts only. Never reads a value into the result."""
    if raw is None:
        return {"raw_kind": "absent", "output_fields": []}
    out = {"raw_kind": "empty", "output_fields": []}
    tool_calls = getattr(raw, "tool_calls", None) or []
    content = getattr(raw, "content", "")
    if tool_calls:
        args = tool_calls[0].get("args") if isinstance(tool_calls[0], dict) else None
        out["raw_kind"] = "tool_call"
        out["output_fields"] = field_names(args) if isinstance(args, dict) else []
    elif isinstance(content, str) and content.strip():
        try:
            doc = json.loads(content)
        except ValueError:
            out["raw_kind"] = "text_non_json"
        else:
            out["raw_kind"] = "text_json" if isinstance(doc, dict) else "text_json_not_object"
            out["output_fields"] = field_names(doc) if isinstance(doc, dict) else []
    elif isinstance(content, list) and content:
        out["raw_kind"] = "content_blocks"
    finish = (getattr(raw, "response_metadata", None) or {}).get("finish_reason")
    if isinstance(finish, str) and FINISH.fullmatch(finish):
        out["finish_reason"] = finish
    return out


def _usage(record, raw):
    usage = getattr(raw, "usage_metadata", None)
    if isinstance(usage, dict):
        record["input_tokens"] = _int(usage.get("input_tokens"))
        record["output_tokens"] = _int(usage.get("output_tokens"))
        record["total_tokens"] = _int(usage.get("total_tokens"))
        record["tokens"] = record["total_tokens"]


def _record(name, decision, offered, correction):
    return {
        "provider": name,
        "model": CFG["models"][name],
        "decision": decision,
        "outcome": "attempted",
        "tokens": None,
        "input_tokens": None,
        "output_tokens": None,
        "total_tokens": None,
        "sdk_max_retries": SDK_MAX_RETRIES[name],
        "provider_requests": None,
        "reason_code": None,
        "contract": CONTRACT_VERSION,
        "permitted_actions": len(offered) + 2,  # candidates plus inspect and abstain
        "correction": correction,
    }


async def _ask(name, factory, prompt, record):
    """One provider attempt. Returns a validated Pick or raises ProviderOutput / transport errors."""
    runner = factory(name).with_structured_output(Pick, include_raw=True)
    async with asyncio.timeout(L["model_seconds"]):
        response = await runner.ainvoke(prompt)
    response = response if isinstance(response, dict) else {"parsed": response, "raw": None}
    raw = response.get("raw")
    _usage(record, raw)
    record.update(shape_of(raw))
    parsed = response.get("parsed")
    if parsed is None:
        seen = record["raw_kind"] not in ("absent", "empty") or response.get("parsing_error") is not None
        raise ProviderOutput(Reason.PROVIDER_SCHEMA_INVALID if seen else Reason.PROVIDER_MISSING_OUTPUT)
    try:
        pick = parsed if isinstance(parsed, Pick) else Pick.model_validate(parsed)
    except ValidationError as exc:
        record["output_fields"] = record.get("output_fields") or []
        raise ProviderOutput(Reason.PROVIDER_SCHEMA_INVALID) from exc
    extra = [n for n in record.get("output_fields", []) if n not in WIRE_FIELDS]
    if extra:
        record["unexpected_fields"] = extra
    return pick


class ProviderOutput(Exception):
    """The provider answered but the answer was not a usable Pick."""

    def __init__(self, code):
        super().__init__(code.value)
        self.code = code


def _note_choice(record, pick):
    choice = (pick.choice or "").strip()
    record["choice_kind"] = (
        "inspect" if choice == "inspect" else "abstain" if choice == "abstain"
        else "candidate" if re.fullmatch(r"s\d{1,4}c\d{1,2}", choice) else "other"
    )
    record["declared_effect"] = pick.effect


def _correction(rejection, offered):
    return {
        "previous_choice_was_refused": rejection.code.value,
        "choose_again_from": [c["id"] for c in offered] + ["inspect", "abstain"],
        "note": "Ids are valid only for the current step. For a click, declare effect saves_quote or estimate_only to match the goal.",
    }


async def decide(goal, view, previous, calls, factory=client, enabled=None, context=None):
    """One planner decision. May use several provider attempts (fallback or one correction).

    Every provider attempt appends one record to `calls`. Records are *attempts
    initiated by the workflow*; `provider_requests` stays None because the pinned
    adapters do not expose an outbound request counter. Token fields stay None
    when the provider did not report them. `context` is trusted data from the runner:
    the candidate objects (with element references), the snapshot epoch and the goal's intent.
    """
    ctx = context or {}
    trusted, epoch, intent = ctx.get("candidates", []), ctx.get("epoch"), ctx.get("intent", "final")
    offered = list(view.get("candidates", []))
    enabled = (
        enabled
        if enabled is not None
        else [n for n, k in (("gemini", "GEMINI_API_KEY"), ("groq", "GROQ_API_KEY")) if os.getenv(k)]
    )
    enabled = [
        n
        for n in enabled
        if not any(c["provider"] == n and c.get("reason_code") in PROVIDER_LEVEL for c in calls)
    ]
    decision = 1 + max((c.get("decision", 0) for c in calls), default=0)
    failures = []
    for name in enabled:
        if len(calls) >= L["model_calls"]:
            break
        correction = None
        while True:  # at most two passes: the choice, then one correction
            record = _record(name, decision, offered, correction is not None)
            calls.append(record)
            began = time.monotonic()
            try:
                pick = await _ask(name, factory, messages(goal, view, previous, correction), record)
                _note_choice(record, pick)
                action, normalized = resolve(pick, trusted, epoch, intent)
                if normalized:
                    record["normalized"] = list(normalized)
                record["outcome"] = "selected"
                record["action"] = action.model_dump(exclude_none=True)
                record["elapsed_s"] = round(time.monotonic() - began, 3)
                return action
            except Rejection as refused:
                record["outcome"] = "rejected"
                record["reason_code"] = refused.code.value
                record["validation"] = refused.detail
                if refused.normalized:
                    record["normalized"] = list(refused.normalized)
                record["elapsed_s"] = round(time.monotonic() - began, 3)
                if correction is None and refused.code in CORRECTABLE and len(calls) < L["model_calls"]:
                    correction = _correction(refused, offered)
                    continue
                raise  # a refused choice is not a provider outage: no fallback, no more attempts
            except ProviderOutput as bad:
                record["outcome"] = bad.code.value
                record["reason_code"] = bad.code.value
                record["elapsed_s"] = round(time.monotonic() - began, 3)
                failures.append(bad.code)
                break
            except Exception as exc:
                code = failure_code(exc)
                record["outcome"] = type(exc).__name__
                record["reason_code"] = code.value
                record["error_code"] = error_code(exc)
                record["elapsed_s"] = round(time.monotonic() - began, 3)
                failures.append(code)
                break
    if len(calls) >= L["model_calls"]:
        raise EvidenceError("model_call_limit", Reason.PLANNER_BUDGET_EXHAUSTED)
    if failures and all(code == Reason.PROVIDER_TIMEOUT for code in failures):
        raise EvidenceError("model_providers_unavailable", Reason.PROVIDER_TIMEOUT)
    output = [c for c in failures if c in (Reason.PROVIDER_MISSING_OUTPUT, Reason.PROVIDER_SCHEMA_INVALID)]
    if failures and len(output) == len(failures):
        # Providers answered; no usable action came back. This is not an outage.
        raise EvidenceError("model_output_unusable", failures[-1])
    raise EvidenceError("model_providers_unavailable", Reason.PROVIDER_UNAVAILABLE)


decide.wants_context = True
