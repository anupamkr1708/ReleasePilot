"""Controlled advisers exercise the protocol. No hosted model or live credentials."""

import asyncio
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from langgraph.errors import NodeCancelledError
from pydantic import ValidationError

from releasepilot.engine.errors import Refused
from releasepilot.engine.spec import load
from releasepilot.planning.__main__ import demo, schemas
from releasepilot.planning.contracts import Goal, Limits, Scope, compile_catalog, public_pin
from releasepilot.planning.graph import parse, preview
from releasepilot.planning.provider import GroqAdvisor, Reply, invoke
from scripts.p3_evaluate import DATA, check, dry_run
from scripts.p3_score import score


@pytest.fixture
def source(tmp_path):
    shutil.copytree(DATA / "prints", tmp_path / "cases")
    path = tmp_path / "cases/profile.json"
    scope = Scope.model_validate_json(path.with_name("scope.json").read_bytes())
    return path, compile_catalog(load(path), scope)


def goal(**kw):
    return Goal.model_validate_json(
        json.dumps(dict(target="prints", operation="accession", effect="test_write") | kw)
    )


def request(src, g=None, **kw):
    path, c = src
    return asyncio.run(preview(path, c, g or goal(objective="Choose an artwork"), review=c.pin, **kw))


class Controlled:
    def __init__(self, *responses):
        self.items = iter(responses)
        self.messages = []

    async def ask(self, message):
        msg = json.loads(message)
        self.messages.append(msg)
        response = next(self.items)
        if response == "slow":
            await asyncio.sleep(5)
        if response == "cancel":
            raise asyncio.CancelledError
        if response == "fail":
            raise RuntimeError("private text")
        if response == "rank":
            response = json.dumps(
                dict(decision="propose", ranking=[v["id"] for v in msg["alternatives"][::-1]])
            )
        return Reply(content=response, tokens=7)


@pytest.mark.parametrize(
    "bad",
    [
        {"objective": "http://bad.invalid"},
        {"objective": "X\nY"},
        {"objective": "okay", "scenario": "one"},
        {"effect": "remediation_write"},
        {"grant_id": "any"},
        {"prefer": [{"name": "fee", "direction": "near"}]},
        {"facts": [{"name": "fee", "value": True}]},
        {"scenario": "../x"},
        {"objective": "x" * 221},
    ],
)
def test_reject_inputs(bad):
    with pytest.raises(ValidationError):
        goal(**bad)


@pytest.mark.parametrize(
    "bad",
    [
        "null",
        "[]",
        "{}",
        '{"decision":"propose","ranking":[]}',
        '{"decision":"abstain","ranking":["x"]}',
        '{"decision":"propose","ranking":["x","x"]}',
        '{"decision":"propose","ranking":["x"],"payload":1}',
        '{"decision":"clarify","decision":"abstain","ranking":[]}',
        '{"decision":"clarify","ranking":false}',
        "x" * 1025,
    ],
)
def test_bad_wire(bad):
    with pytest.raises(ValueError):
        parse(bad)


@pytest.mark.parametrize(
    "kwargs,code",
    [
        (dict(operation="other"), "out_of_scope"),
        (dict(effect="read_only"), "out_of_scope"),
        (dict(target="other"), "out_of_scope"),
        (dict(scenario="missing"), "no_candidate"),
        (dict(facts=[dict(name="fee", value=1)] * 2), "contradictory_facts"),
        (dict(facts=[dict(name="fee", value="2")]), "unsupported_fact"),
        (dict(prefer=[dict(name="ticket", direction="min")]), "unsupported_priority"),
    ],
)
def test_no_adviser_before_eligibility(source, kwargs, code):
    a = Controlled("rank")
    result = request(source, goal(**kwargs), advisor=a)
    assert result.reason == code and not result.proposal and not a.messages


def test_reviewed_descriptors(source):
    path, c = source
    scope = c.scope.model_dump(mode="json")
    scope["cards"][0]["facts"][0]["value"] = "wrong"
    with pytest.raises(Refused, match="contradictory"):
        compile_catalog(load(path), Scope.model_validate_json(json.dumps(scope)))
    scope["cards"][1]["facts"][0]["value"] = 3
    with pytest.raises(ValidationError):
        Scope.model_validate_json(json.dumps(scope))


def test_priority_and_ties(source):
    path, c = source
    criteria = goal(prefer=[dict(name="fee", direction="max")])
    assert request(source, criteria).proposal.scenario == "folio-two"
    assert request(source, criteria, arm="exact").status == "clarify"
    scope = c.scope.model_dump(mode="json")
    scope["cards"][0]["facts"][1]["value"] = 7
    both = compile_catalog(load(path), Scope.model_validate_json(json.dumps(scope)))
    assert request((path, both), criteria).reason == "tied_priorities"
    assert request(source, goal(scenario="folio-one"), advisor=Controlled("fail")).calls == 0


def test_private_projection_and_rank(source):
    a = Controlled("rank")
    plan = request(source, advisor=a)
    assert plan.source == "controlled" and plan.calls == 1 and plan.tokens == 7
    assert plan.alternatives == ("folio-two", "folio-one") and plan.proposal.scenario == "folio-two"
    public = json.dumps(a.messages)
    assert all(
        x not in public for x in ("127.0.0.1", "folio", "ledger", "sqlite", "edition", "grant", "expected")
    )
    assert "artwork" not in plan.model_dump_json()
    assert [e.phase for e in plan.events] == ["intake", "eligible", "ask", "validate", "review"]


def test_repair_and_stale(source):
    a = Controlled("bad", "rank")
    plan = request(source, advisor=a)
    assert plan.calls == 2 and plan.tokens == 14 and plan.proposal
    assert [x["schema_correction"] for x in a.messages] == [False, True]
    old = a.messages[0]["alternatives"][0]["id"]
    stale = Controlled(json.dumps(dict(decision="propose", ranking=[old])))
    assert request(source, advisor=stale).reason == "unknown_choice"


@pytest.mark.parametrize(
    "responses,reason,calls",
    [
        (("bad", "bad", "rank"), "invalid_reply", 2),
        (("fail",), "provider_unavailable", 1),
        (('{"decision":"propose","ranking":["invented"]}',), "unknown_choice", 1),
        (('{"decision":"abstain","ranking":[]}',), "advisor_abstained", 1),
    ],
)
def test_no_false_success(source, responses, reason, calls):
    plan = request(source, advisor=Controlled(*responses))
    assert not plan.proposal and plan.reason == reason and plan.calls == calls
    assert "private text" not in plan.model_dump_json()


def test_clarify_bound(source):
    a = Controlled("bad", '{"decision":"clarify","ranking":[]}')
    first = request(source, advisor=a)
    assert first.status == "clarify" and "coastal" in first.question
    assert request(source, answer=(first, "unknown")).reason == "invalid_answer"
    plan = request(source, answer=(first, "folio-one"))
    assert plan.clarified and plan.calls == 2 and len(plan.events) == 10 and plan.proposal
    with pytest.raises(Refused):
        request(source, answer=(plan, "folio-two"))
    with pytest.raises(Refused):
        request(source, goal(), answer=(first, "folio-two"))


def test_deadline_cancel_and_limits(source):
    assert request(source, advisor=Controlled("slow"), limits=Limits(seconds=0.3)).reason == "deadline"
    with pytest.raises(NodeCancelledError):
        request(source, advisor=Controlled("cancel"))
    for limits, reason in [(Limits(calls=0), "call_limit"), (Limits(transitions=1), "transition_limit")]:
        assert request(source, advisor=Controlled("rank"), limits=limits).reason == reason
    assert request(source, advisor=Controlled("bad", "rank"), limits=Limits(calls=1)).calls == 1
    assert request(source, goal(objective="a" * 36), advisor=Controlled("rank")).calls == 0


def test_sdk_projection():
    class Fake:
        def bind(self, **options):
            assert options == {"max_tokens": 192, "response_format": {"type": "json_object"}}
            return self

        async def ainvoke(self, messages, config):
            assert messages[1] == ("human", "test") and config == {"callbacks": []}
            return SimpleNamespace(content="{}", usage_metadata={"total_tokens": 12})

    assert asyncio.run(invoke(lambda name: Fake(), "test")).tokens == 12


def test_provider_pin_and_cap(source, monkeypatch):
    from releasepilot import model

    calls = []

    def unavailable(name):
        calls.append(name)
        raise ValueError

    monkeypatch.setattr(model, "client", unavailable)
    a = GroqAdvisor(approved_public_digest="0" * 64, maximum_requests=1)
    assert request(source, advisor=a).reason == "egress_denied" and not calls
    b = GroqAdvisor(
        approved_public_digest=public_pin(source[1], goal(objective="Choose an artwork")), maximum_requests=1
    )
    r = request(source, advisor=b)
    assert r.cost is r.tokens is None and r.calls == 1 and calls == ["groq"]
    with pytest.raises(Refused):
        asyncio.run(b.ask("again"))


def test_demo_schema_and_freeze():
    assert [x["status"] for x in asyncio.run(demo())] == ["review", "clarify", "abstain"]
    assert schemas() == json.loads(Path("docs/planning-schemas.json").read_bytes())
    assert check() and asyncio.run(dry_run())["max_requests"] == 24
    with pytest.raises(ValueError, match="incomplete"):
        score([], {"one": {}})
