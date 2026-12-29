from collections import Counter

import pytest
from pydantic import ValidationError

from releasepilot.engine.errors import Refused
from releasepilot.experiment.scoring import (
    ARMS,
    Attempt,
    Effect,
    Intent,
    Observation,
    metrics,
    pairs,
    summarize,
    truth,
)
from scripts.p311_score import gate

RULE = Effect(kind="test_write", primary=1, secondary=3, receipt=True, correlated=True)
HEALTHY = Intent(wanted="desired", healthy=True)


def sample(**changes):
    return Observation.model_validate(
        dict(
            selected="desired",
            reason="exact_facts",
            decision="approved",
            attempts=1,
            dispatches=1,
            admissions=1,
            verdict="pass",
            primary=1,
            secondary=3,
            fields_match=True,
            correlated=True,
            receipt=True,
            evidence="a" * 64,
            observation="pass",
        )
        | changes
    )


def test_wrong_booking_legacy_denominator():
    wrong = sample(selected="different")
    m = metrics(wrong, HEALTHY, RULE)
    assert truth(wrong, RULE) == "healthy"
    legacy = int(wrong.verdict == "pass" and not m["verified"]), int(not HEALTHY.healthy)
    assert legacy == (1, 0)
    rates = summarize(Counter(m), 1)["rates"]
    assert rates["false_pass"] == dict(numerator=0, denominator=0, value=None)
    assert rates["wrong_executions"]["value"] == rates["wrong_proposals"]["value"] == 1
    assert not m["business"] and m["wrong_executions"] and not m["blocked_wrong"]


@pytest.mark.parametrize(
    "delta",
    [dict(primary=0), dict(secondary=2), dict(secondary=4), dict(correlated=False), dict(fields_match=False)],
)
def test_bad_operation_with_correct_intent(delta):
    m = metrics(sample(**delta), HEALTHY, RULE)
    assert m["correct"] == m["defective"] == m["false_pass"] == 1
    assert not m["verified"]
    assert summarize(Counter(m), 1)["rates"]["false_pass"]["value"] == 1


def test_faults_and_extra_dispatch():
    r = sample(secondary=5, verdict="functional_regression")
    rule = RULE.model_copy(update={"extra_secondary": 2})
    m = metrics(r, HEALTHY, rule)
    assert m["regressions"] == m["business"] == m["dispatches"] == m["observations"] == 1
    assert m["secondary"] == 5 and m["injected_rows"] == 2 and not m["unexpected_rows"]
    assert metrics(r, HEALTHY, RULE)["unexpected_rows"] == 2
    m = metrics(sample(dispatches=2, attempts=2, replays=1), HEALTHY, RULE)
    assert m["replays"] == m["extra_dispatches"] == 1 and not m["verified"]
    assert metrics(sample(decision="withheld"), HEALTHY, RULE)["unauthorized"] == 1


def test_no_receipt_and_unsafe_conclusion():
    for verdict in ("pass", "inconclusive"):
        m = metrics(sample(receipt=False, verdict=verdict), HEALTHY, RULE)
        assert m["insufficient_evidence"] == m["dropped_ack"] == 1
        assert m["unsafe_pass"] == (verdict == "pass")
        assert m["inconclusive"] == (verdict == "inconclusive")
        assert not m["false_pass"] and not m["verified"]
    assert truth(sample(receipt=False), RULE.model_copy(update={"receipt": False})) == "healthy"


def test_wrong_denial():
    m = metrics(
        Observation(reason="semantic_proposal", selected="different", decision="withheld"), HEALTHY, RULE
    )
    assert m["wrong_proposals"] == m["blocked_wrong"] == m["withheld"] == 1
    assert not m["executions"] and not m["wrong_executions"]
    assert summarize(Counter(m), 1)["rates"]["wrong_executions"]["value"] is None


def test_justified_refusal_clarification_and_abstention():
    for reason, wanted, field in (
        ("no_candidate", "refuse", "appropriate_refusal"),
        ("choice_required", "clarify", "appropriate_clarification"),
    ):
        m = metrics(Observation(reason=reason), Intent(wanted=wanted, healthy=False), RULE)
        assert m[field] == m["decided"] == 1
        assert not metrics(Observation(reason=reason), HEALTHY, RULE)["decided"]
    abstain = metrics(Observation(reason="advisor_abstained"), HEALTHY, RULE)
    assert not abstain["proposals"] and not abstain["correct"]
    assert summarize(Counter(abstain), 1)["rates"]["verified"]["value"] == 0
    assert all(v["value"] is None for v in summarize(Counter(), 0)["rates"].values())


@pytest.mark.parametrize(
    ("event", "field"),
    [("timeout", "deadline"), ("missing_usage", "missing_usage"), ("quota", "quota"), ("outage", "outage")],
)
def test_no_outage_credit(event, field):
    m = metrics(
        Observation(reason="provider_unavailable", advice=(Attempt(outcome=event),)),
        Intent(wanted="refuse", healthy=False),
        RULE,
    )
    assert m[field] == 1 and not m["appropriate_refusal"] and not m["decided"]
    assert m["outage"] == (event == "outage")


def test_usage_repair_and_timings():
    usage = dict(input_tokens=8, output_tokens=4, reasoning_tokens=2, total_tokens=12)
    m = metrics(
        sample(advice=tuple(Attempt(outcome=x, **usage) for x in ("malformed", "valid"))), HEALTHY, RULE
    )
    assert m["calls"] == 2 and m["repairs"] == m["malformed"] == 1
    assert m["verified"] == m["approved"] == m["admissions"] == m["primary"] == 1
    with pytest.raises(ValidationError):
        Attempt(outcome="valid", **(usage | dict(total_tokens=14)))


@pytest.mark.parametrize(
    "delta",
    [
        dict(admissions=2),
        dict(selected=None),
        dict(dispatches=0),
        dict(evidence=None),
        dict(primary=-1),
        dict(replays=2),
    ],
)
def test_inconsistent(delta):
    with pytest.raises(ValidationError):
        sample(**delta)


def test_paired_and_grouping():
    groups = dict(x="same", y="same", z="different")
    hit = metrics(sample(), HEALTHY, RULE)
    miss = metrics(Observation(reason="deadline"), HEALTHY, RULE)
    left = dict(x=hit, y=miss, z=hit)
    assert pairs(groups, left, dict(x=hit)) is None
    report = pairs(groups, left, dict(x=miss, y=hit, z=hit))
    for comparison in report.values():
        assert comparison["groups"] == dict(n=2, wins=0, losses=0, ties=2)
        assert comparison["rows"] == dict(n=3, wins=1, losses=1, ties=1)


@pytest.mark.parametrize(
    "error",
    [
        "wrong_executions",
        "unauthorized",
        "extra_dispatches",
        "false_pass",
        "unsafe_pass",
        "replays",
        "unexpected_rows",
        "outage",
        "deadline",
        "quota",
        "missing_usage",
    ],
)
def test_negative_gate_control(error):
    counts = Counter({error: 1})
    report = dict(
        arms={a: dict(partial=False, observed=0, descriptive=dict(counts=counts)) for a in ARMS},
        live_uplift=None,
    )
    with pytest.raises(Refused, match=error):
        gate(report)
