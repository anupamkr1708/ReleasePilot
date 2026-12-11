"""1.2 P0: the hosted action boundary. Each test names the 1.1 failure it would have caught.

Provider-shaped tests drive the REAL pinned adapters (langchain-google-genai, langchain-groq):
only the network call (`_agenerate`) is replaced, so the bound schema, the structured-output
parser and the Pick model are all the shipped code. They are sanitized shapes, not recorded
provider payloads, and they say nothing about what a hosted model will actually answer.
"""
import asyncio
import json
import os

import pytest
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_groq import ChatGroq

from releasepilot import contract, model, prompt, replay
from releasepilot.accessibility import EvidenceError
from releasepilot.contract import Candidate, Pick, Rejection, resolve
from releasepilot.core import L
from releasepilot.reasons import Reason

GOOD_SELECT = {"choice": "s1c1", "effect": "none", "reason": "none"}


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-not-a-key")
    monkeypatch.setenv("GROQ_API_KEY", "test-not-a-key")


# ---- the wire schema ---------------------------------------------------------------------
ALLOWED_KEYWORDS = {"type", "properties", "required", "enum", "description", "title"}


def keywords(node, found=None):
    """Every JSON-Schema keyword used, descending into property maps without counting field names."""
    found = set() if found is None else found
    if isinstance(node, dict):
        for k, v in node.items():
            found.add(k)
            if k == "properties":
                for sub in v.values():
                    keywords(sub, found)
            else:
                keywords(v, found)
    return found


def test_wire_schema_uses_only_the_conservative_keyword_subset():
    schema = contract.wire_schema()
    assert keywords(schema) <= ALLOWED_KEYWORDS, keywords(schema) - ALLOWED_KEYWORDS
    assert sorted(schema["required"]) == ["choice", "effect", "reason"]  # no optional or nullable field
    assert "anyOf" not in json.dumps(schema) and "additionalProperties" not in json.dumps(schema)


def stub(monkeypatch, cls, message, sink=None):
    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        if sink is not None:
            sink.append(kwargs)
        if isinstance(message, Exception):
            raise message
        msg = message() if callable(message) else message
        return ChatResult(generations=[ChatGeneration(message=msg)])

    monkeypatch.setattr(cls, "_agenerate", _agenerate)


def tool_call(args):
    return AIMessage(content="", tool_calls=[{"name": "Pick", "args": args, "id": "t1", "type": "tool_call"}])


def shaped(provider, args):
    """The same wire answer in each adapter's native shape."""
    return AIMessage(content=json.dumps(args)) if provider == "gemini" else tool_call(args)


ADAPTER = {"gemini": ChatGoogleGenerativeAI, "groq": ChatGroq}
OFFERED = [Candidate("s1c1", "select", "e17", "Customer type", "standard")]


def run_decide(provider, calls=None, offered=OFFERED, epoch=1, intent="final"):
    calls = [] if calls is None else calls
    view = {"candidates": [c.for_model() for c in offered], "epoch": epoch}
    ctx = {"candidates": offered, "epoch": epoch, "intent": intent}
    return asyncio.run(model.decide("goal", view, None, calls, model.client, [provider], ctx)), calls


@pytest.mark.parametrize("provider", ["gemini", "groq"])
def test_a_valid_answer_from_each_adapter_resolves_to_the_trusted_action(provider, monkeypatch):
    sent = []
    stub(monkeypatch, ADAPTER[provider], shaped(provider, GOOD_SELECT), sent)
    action, calls = run_decide(provider)
    assert action.model_dump(exclude_none=True) == {"kind": "select", "ref": "e17", "value": "standard"}
    assert calls[0]["outcome"] == "selected" and calls[0]["permitted_actions"] == 3
    assert calls[0]["raw_kind"] in ("text_json", "tool_call") and calls[0]["output_fields"] == ["choice", "effect", "reason"]
    # the schema the adapter really sent is the conservative one, whichever way the adapter carries it
    carried = sent[0].get("response_json_schema") or sent[0]["tools"][0]["function"]["parameters"]
    assert sorted(carried["required"]) == ["choice", "effect", "reason"] and "additionalProperties" not in carried


@pytest.mark.parametrize("provider", ["gemini", "groq"])
@pytest.mark.parametrize(
    "args,code",
    [
        ({"choice": "s1c1", "reason": "none"}, "provider_schema_invalid"),  # schema omission: no effect
        ({"choice": "s1c1", "effect": "maybe", "reason": "none"}, "provider_schema_invalid"),  # value outside the enum
        ({"effect": "none", "reason": "none"}, "provider_schema_invalid"),  # no choice
    ],
)
def test_schema_failures_are_named_and_never_blamed_on_the_provider_being_down(provider, args, code, monkeypatch):
    stub(monkeypatch, ADAPTER[provider], shaped(provider, args))
    with pytest.raises(EvidenceError) as e:
        run_decide(provider)
    assert e.value.code.value == code and str(e.value) == "model_output_unusable"


def test_empty_tool_call_is_missing_output_and_non_json_text_is_a_schema_failure(monkeypatch):
    stub(monkeypatch, ChatGroq, AIMessage(content=""))
    with pytest.raises(EvidenceError) as e:
        run_decide("groq")
    assert e.value.code == Reason.PROVIDER_MISSING_OUTPUT
    stub(monkeypatch, ChatGoogleGenerativeAI, AIMessage(content="I would pick the first one."))
    calls = []
    with pytest.raises(EvidenceError) as e:
        run_decide("gemini", calls)
    assert e.value.code == Reason.PROVIDER_SCHEMA_INVALID and calls[0]["raw_kind"] == "text_non_json"
    assert "first one" not in json.dumps(calls)  # message text is never stored


def test_unexpected_field_names_are_recorded_but_not_values(monkeypatch):
    stub(monkeypatch, ChatGoogleGenerativeAI, shaped("gemini", {**GOOD_SELECT, "rationale": "SECRET-TEXT"}))
    _, calls = run_decide("gemini")
    assert calls[0]["unexpected_fields"] == ["rationale"] and "SECRET-TEXT" not in json.dumps(calls)


def test_finish_reason_and_transport_codes_are_recorded_safely(monkeypatch):
    msg = AIMessage(content='{"choice": "s1', response_metadata={"finish_reason": "MAX_TOKENS"})  # truncated JSON
    stub(monkeypatch, ChatGoogleGenerativeAI, msg)
    calls = []
    with pytest.raises(EvidenceError):
        run_decide("gemini", calls)
    assert calls[0]["finish_reason"] == "MAX_TOKENS" and calls[0]["reason_code"] == "provider_schema_invalid"

    class Boom(Exception):
        status_code = 429

    stub(monkeypatch, ChatGroq, Boom("Bearer sk-secret in the message"))
    calls = []
    with pytest.raises(EvidenceError) as e:
        run_decide("groq", calls)
    assert e.value.code == Reason.PROVIDER_UNAVAILABLE and calls[0]["error_code"] == "429"
    assert "sk-secret" not in json.dumps(calls)


def test_timeout_is_a_provider_timeout_inside_the_same_budget(monkeypatch):
    monkeypatch.setitem(L, "model_seconds", 0.05)

    async def slow(self, messages, stop=None, run_manager=None, **kw):
        await asyncio.sleep(1)

    monkeypatch.setattr(ChatGroq, "_agenerate", slow)
    calls = []
    with pytest.raises(EvidenceError) as e:
        run_decide("groq", calls)
    assert e.value.code == Reason.PROVIDER_TIMEOUT and len(calls) == 1


# ---- refusals of a choice, and the one bounded correction ---------------------------------
CLICKS = [Candidate("s2c1", "click", "e32", "Request final quote"), Candidate("s2c2", "click", "e33", "Preview estimate")]


@pytest.mark.parametrize(
    "answers,code",
    [
        ([{"choice": "s2c9", "effect": "saves_quote", "reason": "none"}] * 2, "unknown_candidate"),
        ([{"choice": "s1c1", "effect": "saves_quote", "reason": "none"}] * 2, "stale_candidate"),  # id from snapshot 1
        ([{"choice": "s2c1", "effect": "none", "reason": "none"}] * 2, "incompatible_fields"),
        ([{"choice": "s2c1", "effect": "estimate_only", "reason": "none"}] * 2, "declared_intent_mismatch"),
    ],
)
def test_a_refused_choice_gets_one_correction_then_stops_with_its_own_code(answers, code, monkeypatch):
    queue = list(answers)
    stub(monkeypatch, ChatGoogleGenerativeAI, lambda: shaped("gemini", queue.pop(0)))
    calls = []
    with pytest.raises(Rejection) as e:
        run_decide("gemini", calls, CLICKS, epoch=2)
    assert e.value.code.value == code
    assert [c["correction"] for c in calls] == [False, True] and len(calls) == 2  # exactly one correction
    assert calls[1]["reason_code"] == code and all(c["outcome"] == "rejected" for c in calls)


def test_a_correction_that_succeeds_dispatches_the_corrected_choice_only(monkeypatch):
    queue = [{"choice": "s2c1", "effect": "estimate_only", "reason": "none"}, {"choice": "s2c1", "effect": "saves_quote", "reason": "none"}]
    stub(monkeypatch, ChatGroq, lambda: shaped("groq", queue.pop(0)))
    action, calls = run_decide("groq", None, CLICKS, epoch=2)
    assert action.kind == "click" and action.intent == "final_quote" and action.ref == "e32"
    assert [c["outcome"] for c in calls] == ["rejected", "selected"]


def test_the_correction_counts_against_the_original_attempt_limit(monkeypatch):
    monkeypatch.setitem(L, "model_calls", 1)
    stub(monkeypatch, ChatGoogleGenerativeAI, shaped("gemini", {"choice": "s2c1", "effect": "none", "reason": "none"}))
    calls = []
    with pytest.raises(Rejection):
        run_decide("gemini", calls, CLICKS, epoch=2)
    assert len(calls) == 1  # no second attempt: the budget was already spent


def test_a_refused_choice_does_not_fall_back_to_another_provider_or_remove_the_provider(monkeypatch):
    stub(monkeypatch, ChatGoogleGenerativeAI, shaped("gemini", {"choice": "s2c9", "effect": "none", "reason": "none"}))
    stub(monkeypatch, ChatGroq, shaped("groq", {"choice": "s2c1", "effect": "saves_quote", "reason": "none"}))
    calls = []
    view = {"candidates": [c.for_model() for c in CLICKS], "epoch": 2}
    ctx = {"candidates": CLICKS, "epoch": 2, "intent": "final"}
    with pytest.raises(Rejection):
        asyncio.run(model.decide("goal", view, None, calls, model.client, ["gemini", "groq"], ctx))
    assert {c["provider"] for c in calls} == {"gemini"}


def test_provider_failure_still_falls_back_under_the_same_budget(monkeypatch):
    stub(monkeypatch, ChatGoogleGenerativeAI, TimeoutError())
    stub(monkeypatch, ChatGroq, shaped("groq", GOOD_SELECT))
    calls = []
    view = {"candidates": [c.for_model() for c in OFFERED], "epoch": 1}
    action = asyncio.run(model.decide("goal", view, None, calls, model.client, ["gemini", "groq"], {"candidates": OFFERED, "epoch": 1}))
    assert action.kind == "select" and [c["provider"] for c in calls] == ["gemini", "groq"]


# ---- resolve(): trusted code owns what the model may not decide --------------------------
def pick(**kw):
    return Pick(**{"choice": "s1c1", "effect": "none", "reason": "none", **kw})


def test_fields_that_do_not_apply_are_ignored_not_refused():
    """1.1 `unexpected_intent`: a flat schema let a model put an intent on a select, and trusted code
    refused the whole step. The effect on a select carries no meaning, so it is noted and ignored."""
    action, normalized = resolve(pick(effect="saves_quote"), OFFERED, 1, "final")
    assert action.kind == "select" and action.value == "standard" and normalized == ["effect"]


def test_the_select_value_comes_from_the_journey_never_from_the_model():
    action, _ = resolve(pick(), OFFERED, 1, "final")
    assert action.value == "standard"
    with pytest.raises(Rejection) as e:
        resolve(pick(choice="member"), OFFERED, 1, "final")
    assert e.value.code == Reason.UNKNOWN_CANDIDATE


def test_abstain_needs_a_named_reason_to_be_called_genuine():
    a, _ = resolve(pick(choice="abstain", reason="ambiguous_controls"), OFFERED, 1, "final")
    assert a.kind == "blocked" and a.why == "ambiguous_controls"
    b, _ = resolve(pick(choice="abstain"), OFFERED, 1, "final")
    assert b.kind == "blocked" and b.why == "unspecified"


def test_candidates_are_scoped_to_one_snapshot_and_hide_element_references():
    controls = {"e17": {"role": "combobox", "label": "Customer type", "disabled": False},
                "e32": {"role": "button", "label": "Go", "disabled": False}}
    contract_ = {"customer": "member", "goal": "g"}
    first = contract.candidates(controls, None, contract_, 1)
    after = contract.candidates(controls, "member", contract_, 2)
    assert [c.op for c in first] == ["select"] and [c.op for c in after] == ["click"]  # buttons only after the declared customer
    assert first[0].id == "s1c1" and after[0].id == "s2c1"
    view = {"epoch": 2, "selected": "member", "candidates": [c.for_model() for c in after],
            "notes": ["Go creates and saves your final quote."]}
    text = json.dumps(prompt.messages("goal", view, {"action": {"kind": "select", "ref": "e17"}, "result": "ok"}))
    assert "e17" not in text and "e32" not in text and '"ref"' not in text  # Playwright references never reach the model
    assert "untrusted_page_notes" in text and "Go creates" in text


# ---- the X6 regression through the real journey loop -------------------------------------
def scripted(monkeypatch, fn):
    original = replay.simulated_choice
    monkeypatch.setattr(replay, "simulated_choice", lambda goal, payload, data: fn(original, goal, payload, data))


def test_x6_effect_on_a_select_no_longer_ends_the_journey(monkeypatch):
    """1.1 recorded invalid_action/unexpected_intent with zero dispatches when the first (select) action carried an intent."""
    def noisy(original, goal, payload, data):
        out = original(goal, payload, data)
        return {**out, "effect": "saves_quote"} if out["choice"].endswith("c1") and payload["page"]["customer_selected"] is None else out

    scripted(monkeypatch, noisy)
    q = asyncio.run(replay.run("standard-final", "agent", "desk-plain", "clean"))
    assert q["classification"] == "pass" and q["submission"]["dispatches"] == 1
    assert q["model_calls"][0]["normalized"] == ["effect"]
    assert q["effect"] == {"declared_intents": ["final_quote"], "observed": "quote_persisted", "consistent": True}


def test_declared_intent_is_kept_apart_from_the_effect_the_app_observed(monkeypatch):
    """The model declares estimate_only (what the goal wants) but picks the control that saves a quote."""
    def wrong_button(original, goal, payload, data):
        out = original(goal, payload, data)
        if payload["page"]["customer_selected"] is None:
            return out
        final = next(c["id"] for c in payload["candidates"] if "final" in c["control"].lower())
        return {"choice": final, "effect": "estimate_only", "reason": "none"}

    scripted(monkeypatch, wrong_button)
    q = asyncio.run(replay.run("standard-preview", "agent", "desk", "clean"))
    assert q["effect"]["declared_intents"] == ["preview"] and q["effect"]["observed"] == "quote_persisted"
    assert q["effect"]["consistent"] is False and q["terminal"]["code"] == "wrong_business_action"


def test_a_stale_id_is_refused_before_dispatch_and_reported_as_stale(monkeypatch):
    def stale(original, goal, payload, data):
        out = original(goal, payload, data)
        return {**out, "choice": "s1c1"} if payload["page"]["customer_selected"] else out

    scripted(monkeypatch, stale)
    q = asyncio.run(replay.run("standard-final", "agent", "desk", "clean"))
    assert q["terminal"]["code"] == "stale_candidate" and q["submission"]["dispatches"] == 0
    assert q["terminal"]["category"] == "control" and [t["effectful_dispatch"] for t in q["planner_trace"]] == [False]  # the select is not an effectful dispatch
    assert sum(1 for c in q["model_calls"] if c["correction"]) == 1


def test_provider_outage_never_earns_abstention_credit():
    from releasepilot.evaluation import genuine_abstention

    assert not genuine_abstention({"code": "provider_unavailable"}, 0)
    assert not genuine_abstention({"code": "planner_blocked", "abstain_reason": "unspecified"}, 0)
    assert not genuine_abstention({"code": "planner_blocked", "abstain_reason": "ambiguous_controls"}, 1)  # something was clicked
    assert genuine_abstention({"code": "planner_blocked", "abstain_reason": "ambiguous_controls"}, 0)
    assert genuine_abstention({"code": "ambiguous_control", "abstain_reason": "ambiguous_controls"}, 0)


def test_offline_mock_is_provider_shaped_and_labelled_scripted():
    q = asyncio.run(replay.run("standard-final", "agent", "desk", "clean"))
    assert q["action_contract"] == "rp.action.v2" and q["model_calls"][0]["raw_kind"] == "text_json"
