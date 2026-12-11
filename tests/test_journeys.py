import asyncio
import json
from pathlib import Path
import pytest
from releasepilot import replay
from releasepilot.accessibility import EvidenceError, parse
from releasepilot.browser import validate
from releasepilot.core import Action, CONTRACT, Observation, Quote, ROOT, T, classify


CASES = [
    ("standard", "clean", "pass"),
    ("member", "bug", "functional_regression"),
    ("member", "wrong", "inconclusive"),
    ("standard", "failed", "failed_request"),
]


@pytest.mark.parametrize("scenario,case,expected", CASES)
def test_terminal_receipt_hands_off_without_a_finished_call(monkeypatch, scenario, case, expected):
    """1.1: a conclusive receipt ends planning; evidence collection does not buy another call."""

    async def planner(goal, view, previous, calls, *args):
        if not calls:
            ref = next(r for r, c in view["controls"].items() if c["role"] == "combobox")
            action = Action(kind="select", ref=ref, value=scenario)
        elif len(calls) == 1:
            ref = next(r for r, c in view["controls"].items() if c["role"] == "button")
            action = Action(kind="click", ref=ref)
        else:
            pytest.fail("Requested another model call after a terminal receipt")
        calls.append({"outcome": "selected", "provider": "gemini"})
        return action

    monkeypatch.setattr(replay, "decide", planner)
    q = asyncio.run(replay.run(scenario, "agent", "default", case))
    assert q["terminal"]["finish"] == "receipt_handoff" and len(q["model_calls"]) == 2
    assert q["planner_decisions"] == 2 and not q["receipt_at_model_limit"]
    assert [c["kind"] for c in q["choices"]] == ["select", "click"]
    assert q["steps"][-1] == {"tool": "browser_network_requests", "outcome": "ok"}
    assert q["classification"] == expected


@pytest.mark.parametrize("scenario,case,expected", CASES)
def test_receipt_at_model_limit(monkeypatch, scenario, case, expected):
    """The archived 1.0 failure: provider error + fallback exhausted the budget with a receipt visible."""

    async def planner(goal, view, previous, calls, *args):
        if not calls:
            ref = next(r for r, c in view["controls"].items() if c["role"] == "combobox")
            action = Action(kind="select", ref=ref, value=scenario)
        elif len(calls) == 1:
            calls.append({"provider": "gemini", "outcome": "GoogleAPIError"})
            ref = next(r for r, c in view["controls"].items() if c["role"] == "button")
            action = Action(kind="click", ref=ref)
        else:
            pytest.fail("Requested another model call after a terminal receipt")
        calls.append({"outcome": "selected", "provider": "groq" if calls else "gemini"})
        calls.extend([{"outcome": "selected", "provider": "groq"}] * (4 - len(calls)) if len(calls) > 2 else [])
        return action

    monkeypatch.setattr(replay, "decide", planner)
    q = asyncio.run(replay.run(scenario, "agent", "default", case))
    assert q["receipt_at_model_limit"] and len(q["model_calls"]) == 4
    assert q["terminal"]["finish"] == "receipt_handoff"
    assert q["steps"][-1] == {"tool": "browser_network_requests", "outcome": "ok"}
    assert q["classification"] == expected


@pytest.mark.parametrize(
    "case,scenario,mode,verdict",
    [
        ("clean", "standard", "baseline", "pass"),
        ("bug", "member", "baseline", "functional_regression"),
        ("fixed", "member", "baseline", "pass"),
        ("wrong", "member", "agent", "inconclusive"),
        ("offline", "standard", "baseline", "inconclusive"),
        ("failed", "standard", "baseline", "failed_request"),
        ("fallback", "standard", "agent", "pass"),
        ("no_model", "standard", "agent", "inconclusive"),
    ],
)
def test_runner(case, scenario, mode, verdict):
    q = asyncio.run(replay.run(scenario, mode, "default", case))
    assert q["classification"] == verdict
    if case == "wrong":
        assert (
            q["observed"]["customer"] == "standard"
            and q["observed"]["displayed"] == 100
        )
    if case == "bug":
        assert (
            q["observed"]["network_status"],
            q["observed"]["api"]["amount"],
            q["observed"]["displayed"],
        ) == (200, 90, 100)
    if case == "fallback":
        # gemini fails, groq selects; the click is the last decision: the receipt ends planning.
        assert [c["provider"] for c in q["model_calls"]] == ["gemini", "groq", "groq"]
        assert [c["reason_code"] for c in q["model_calls"]][:1] == ["provider_unavailable"]
        assert [c["decision"] for c in q["model_calls"]] == [1, 1, 2]
    assert len(q["model_calls"]) <= 4 and len(q["steps"]) <= 12


def test_different_quote_or_missing_status_is_inconclusive():
    q = Observation(
        customer="member",
        displayed=100,
        quote_id="a" * 32,
        http=200,
        network_status=200,
        api=Quote(id="b" * 32, customer="member", amount=90, currency="INR"),
    )
    assert classify(CONTRACT["journeys"]["member"], q)[0] == "inconclusive"
    q.api.id = q.quote_id
    q.network_status = None
    assert classify(CONTRACT["journeys"]["member"], q)[0] == "inconclusive"


def test_wrong_ref_and_origin_rejected():
    with pytest.raises(EvidenceError):
        validate(
            Action(kind="click", ref="e1"),
            {"e1": {"role": "combobox", "disabled": False}},
        )
    with pytest.raises(EvidenceError):
        parse("- Page URL: https://example.com", T["origin"] + "/")


def test_no_secret_artifacts(monkeypatch):
    from releasepilot.workflow import new
    from releasepilot.core import home

    secret = "private-canary-123456789"
    for key in ("GEMINI_API_KEY", "GROQ_API_KEY", "GITHUB_PERSONAL_ACCESS_TOKEN"):
        monkeypatch.setenv(key, secret)
    asyncio.run(new("standard", "agent", case="no_model"))
    for path in home().rglob("*"):
        if path.is_file():
            assert secret.encode() not in path.read_bytes()


def test_ambiguous_receipt_fails_closed():
    body = '- heading "Request failed | standard | HTTP 502" [level=2]'
    fence = chr(96) * 3
    text = f"### Page\n- Page URL: {T['origin']}/\n### Snapshot\n{fence}yaml\n{body}\n{body}\n{fence}"
    with pytest.raises(EvidenceError):
        parse(text, T["origin"] + "/")
