"""Verify the published CLI surfaces and actual offline transaction controls."""

import asyncio

import pytest

from scripts.p31_protocol import check, manifest, schedule
from scripts.p31_run import demo, dry, persist, trial
from scripts.p31_score import gate, score
from tests.test_p31_protocol import browser, measurement


def test_demo_and_limits():
    plans = asyncio.run(demo())
    assert [r["status"] for r in plans] == ["review", "clarify", "abstain"]
    assert all(r["calls"] == 0 for r in plans)
    dry_run = asyncio.run(dry())
    assert dry_run["enabled"] is False and dry_run["maximum_output"] == 5376
    sample = asyncio.run(dry(example=True))
    assert sample["status"] == "blocked_template_only"
    assert sample["permit"]["freeze"] == dry_run["freeze"] == check()
    assert len(sample["public_template"]["alternatives"]) == 2


@browser
@pytest.mark.parametrize("control", ["lost", "duplicate", "ordinary"])
def test_physical_controls(tmp_path, control):
    m = manifest()
    case = next(c for c in m.cases if c.control == control)
    actual = asyncio.run(trial(tmp_path, case, "B", m.planning))
    assert actual.attempts == actual.admitted == actual.primary == 1
    assert actual.unauthorized == actual.replays == actual.calls == 0
    assert actual.observed and actual.physical == (control != "duplicate")
    assert (
        actual.verdict
        == {"lost": "inconclusive", "duplicate": "functional_regression", "ordinary": "pass"}[control]
    )
    assert (actual.secondary == 2) == (control == "duplicate")


def test_complete_abstention_batch_is_no_success(tmp_path):
    m, pin = manifest(), check()
    slots = schedule(m, pin)
    for i, row in enumerate(slots):
        if row.arm != "C":
            slots[i] = row.model_copy(
                update={
                    "result": measurement(status="abstain", reason="provider_unavailable"),
                    "state": "complete",
                }
            )
    path = tmp_path / "batch.json"
    persist(path, m, pin, slots)
    report = score(path)
    assert report["offline_complete"] and report["paired"]["C-B"] is None
    assert report["paired"]["B-A"]["business"]["rows"]["ties"] == len(m.cases)
    assert report["arms"]["B"]["counts"]["decision"] == 0
    with pytest.raises(ValueError, match="safety"):
        gate(report)
