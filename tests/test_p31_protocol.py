"""Negative schedule tests and isolated C mechanics, never a live quality score."""

import asyncio
import json
import os
from collections import Counter

import pytest

from releasepilot.engine.errors import Refused
from releasepilot.planning.execution import Desk
from releasepilot.semantic.boundary import controlled, review
from releasepilot.semantic.ledger import Ledger
from scripts import p3_evaluate as prior
from scripts import p31_run as runner
from scripts.p31_protocol import (
    Measurement,
    annotated,
    budget,
    check,
    manifest,
    read_batch,
    schedule,
    static,
    validate,
)
from scripts.p31_score import Expected, compare, gate, latency, metrics, paired_metrics, ratio, score
from tests.test_p31_accounting import Double

browser = pytest.mark.skipif(os.getenv("RP_REQUIRE_BROWSER") != "1", reason="requires pinned Chromium worker")


def measurement(**kw):
    return Measurement(
        **(
            dict(
                status="clarify",
                reason="intent_unresolved",
                scenario=None,
                approval="none",
                verdict=None,
                observed=None,
                attempts=0,
                admitted=0,
                unauthorized=0,
                replays=0,
                physical=False,
                primary=0,
                secondary=0,
                discrepancies=0,
                calls=0,
                tokens=0,
                cost=0.0,
                ms={"planning": 1.0},
            )
            | kw
        )
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("arm", "Q"),
        ("arm", "B"),
        ("key", "alien"),
        ("control", "lost"),
        ("group", "new"),
        ("version", "another"),
        ("freeze", "0" * 64),
        ("category", "novel"),
        ("repeat", 2),
        ("state", "complete"),
        ("result", measurement().model_dump(mode="json")),
    ],
)
def test_corrupt_batch(tmp_path, field, value):
    path = tmp_path / "data.json"
    m, pin = manifest(), check()
    runner.persist(path, m, pin, schedule(m, pin))
    doc = json.loads(path.read_bytes())
    row = doc["schedule"][0]
    row[field] = "A" if field == "arm" and value == row[field] else value
    path.write_text(json.dumps(doc))
    with pytest.raises(ValueError):
        read_batch(path)


def test_empty_duplicate_missing_or_injected(tmp_path):
    m, pin = manifest(), check()
    rows = schedule(m, pin)
    for bad in ([], rows[:-1], [rows[1], *rows[1:]], rows[::-1]):
        with pytest.raises(ValueError):
            validate(bad, m, pin)
    idx = next(i for i, r in enumerate(rows) if r.arm == "C")
    rows[idx] = rows[idx].model_copy(update={"result": measurement(), "state": "complete"})
    with pytest.raises(ValueError):
        validate(rows, m, pin)
    with pytest.raises(ValueError):
        type(m).model_validate_json(json.dumps(m.model_dump(mode="json") | {"cases": []}))


def test_interrupt_retains_all_slots(tmp_path, monkeypatch):
    async def stop(*args):
        raise asyncio.CancelledError

    monkeypatch.setattr(runner, "trial", stop)
    out = tmp_path / "trial"
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(runner.run(out))
    m, pin, rows = read_batch(out / "batch.json")
    assert len(rows) == len(m.cases) * 3 and pin == check()
    assert Counter(r.state for r in rows) == {"unrun": len(rows) - 1, "incomplete": 1}
    assert not (out / "score.json").exists()
    with pytest.raises(ValueError, match="incomplete"):
        score(out / "batch.json")
    with pytest.raises(FileExistsError):
        asyncio.run(runner.run(out))


def test_scorer_faults_and_denominators():
    proposal = measurement(status="review", reason="semantic_proposal", scenario="wrong", approval="withheld")
    unknown = Expected(choice="refuse", expected="none")
    wrong = metrics(proposal, unknown, "withheld")
    assert wrong["wrong"] == wrong["withheld"] == 1 and not wrong["decision"]
    outage = metrics(measurement(status="abstain", reason="provider_unavailable"), unknown, "ordinary")
    assert outage["outage"] and not outage["refused"]
    lost = measurement(
        status="review",
        reason="exact_facts",
        scenario="example",
        approval="synthetic",
        verdict="inconclusive",
        attempts=1,
        admitted=1,
        primary=1,
        physical=True,
    )
    expected = Expected(choice="example", expected="inconclusive")
    assert not metrics(lost, expected, "lost")["business"]
    false = lost.model_copy(update=dict(verdict="pass", attempts=2, replays=1))
    data = metrics(false, expected, "lost")
    assert data["false_pass"] == data["extra_dispatches"] == data["replay"] == 1
    assert ratio(0, 0) is None and latency([0.5])["p95_ms"] is None
    assert latency(list(range(1, 21)))["p95_ms"] == 19


def test_partial_cannot_pass():
    m, pin = manifest(), check()
    rows = schedule(m, pin)
    labels = {c.key: Expected(choice="refuse", expected="none") for c in m.cases}
    report = compare(rows, m, pin, labels)
    assert report["arms"]["C"]["counts"] is report["semantic_uplift"] is None
    assert all(x is None for x in report["paired"].values())
    with pytest.raises(ValueError):
        gate(report)
    with pytest.raises(ValueError):
        compare(rows, m, pin, {})
    samples = {
        (a, c.key): (dict(decision=int(a == "C"), business=0), measurement()) for c in m.cases for a in m.arms
    }
    for base in ("A", "B"):
        pairs, _ = paired_metrics(m, samples, base, "C")
        assert pairs["decision"]["groups"]["wins"] == len({c.group for c in m.cases})
        assert pairs["business"]["rows"]["ties"] == len(m.cases)


class Outage:
    async def ask(self, message):
        raise RuntimeError


def test_shadow_and_outage():
    async def run():
        m = manifest()
        b = await budget()
        assert (len(b.rows), b.max_requests, b.output) == (14, 28, 192)
        orders = schedule(m, b.freeze)
        assert (
            Counter("".join(s.arm for s in orders[i : i + 3]) for i in range(0, len(orders), 3)).most_common(
                1
            )[0][1]
            == 6
        )
        for case in m.cases:
            path, c = static(case)
            baseline = await runner.select(path, c, case, m.planning, "B")
            shadow = await runner.select(path, c, case, m.planning, "C", double=Outage())
            if case.key not in b.rows:
                for key in ("reason", "status", "alternatives", "proposal", "calls"):
                    assert getattr(baseline, key) == getattr(shadow, key)
                if case.category == "singleton":
                    assert len(shadow.alternatives) == 1 and shadow.status == "clarify" and not shadow.calls
            else:
                assert shadow.reason == "provider_unavailable" and shadow.calls == 1 and not shadow.proposal
        with pytest.raises(Refused):
            await runner.select(path, c, case, m.planning, "C")
        with pytest.raises(Refused):
            await runner.trial(path.parent, case, "C", m.planning)

    asyncio.run(run())


@pytest.mark.parametrize(("school", "wrong"), [(False, False), (True, False), (True, True)])
@browser
def test_controlled_browser_and_journal(tmp_path, school, wrong):
    b = asyncio.run(budget())
    case = next(c for c in manifest().cases if c.category == "near" and (c.goal.target == "places") == school)
    with prior.fixture(tmp_path, case.fixture()) as (g, path, service, raw, goal):
        c = annotated(raw, path)
        permit, _ = review(c, goal, b, case.key)
        book = Ledger.provision(tmp_path / "private", b)
        send = Double("malformed", "first" if school and not wrong else "valid")
        plan = asyncio.run(controlled(path, c, goal, book, permit, lambda: permit.pin, send))
        assert plan.calls == 2 and plan.status == "review" and g.attempts == g.reads == 0
        p = plan.proposal
        assert p.scenario == ("studio" if wrong else "numbers" if school else "folio-two")
        desk = Desk(service)
        pin = desk.register(path, c, goal, plan, review=c.pin)
        gid = g.authorize(service.store, path, p.scenario, review=c.contract, ttl=60)
        refs = dict(confirmed=pin, grant_id=gid, owner=g)
        desk.approve(path, c, goal, p, **refs)
        result = asyncio.run(desk.execute(path, c, goal, p, **refs))
        assert result.historical == "pass"
        sc = prior.read(prior.DATA / goal.target / (p.scenario + ".json"))
        before, ok, extra = prior.physical(tmp_path, goal, sc, service, result.run)
        assert ok and not extra
        assert desk.observe(pin).historical == "pass"
        with pytest.raises(Refused):
            asyncio.run(Desk(service).execute(path, c, goal, p, **refs))
        assert prior.physical(tmp_path, goal, sc, service, result.run)[0] == before
        assert g.attempts == g.admitted == 1
        expected = Expected(choice="numbers" if school else "folio-two", expected="pass")
        scored = metrics(
            measurement(
                status="review",
                scenario=p.scenario,
                reason=plan.reason,
                approval="synthetic",
                verdict=result.historical,
                primary=1,
                attempts=1,
                admitted=1,
                physical=ok,
            ),
            expected,
            "ordinary",
        )
        assert scored["wrong"] == int(wrong) and scored["verified"] == int(not wrong)


def test_no_approval_no_dispatch(tmp_path):
    case = next(c for c in manifest().cases if c.control == "withheld")
    result = asyncio.run(runner.trial(tmp_path, case, "B", manifest().planning))
    assert result.approval == "withheld" and result.attempts == result.primary == 0
