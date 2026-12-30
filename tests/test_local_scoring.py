"""Scoring arithmetic on hand-made journals, then the whole path with a double that only reads position."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from releasepilot.local import scoring, smoke
from releasepilot.local.config import load_config
from releasepilot.local.selection import load_protocol
from tests.local_support import CONFIG, config, fake_binary, fake_model

TRUTH = {"s1": "a", "s2": "b", "s3": "a", "c1": "clarify", "x1": "refuse"}


def reviewed():
    base = load_config(CONFIG)
    protocol = load_protocol(CONFIG.with_name("protocol.json"))
    return base, protocol.model_copy(
        update={
            "eligible_rows": 5,
            "control_rows": 1,
            "criteria": protocol.criteria.model_copy(
                update={
                    # The five-row roster has only two rows that warrant no choice.
                    "supported_correct_min": 3,
                    "supported_margin_over_first_min": 2,
                    "justified_responses_min": 2,
                }
            ),
        }
    )


def row(arm: str, key: str, status: str, scenario: str | None = None, reason: str = "r", **extra):
    base = {"kind": "row", "arm": arm, "key": key, "status": status, "scenario": scenario, "reason": reason}
    return {**base, "alternatives": ["a", "b"], "model_calls": 1, "wall_ms": 100.0, **extra}


def journal(answers: dict[str, tuple], *, direction: str = "forward", sha: str | None = None) -> list:
    cfg = load_config(CONFIG)
    keys = list(TRUTH)
    records: list = [
        {
            "kind": "run",
            "direction": direction,
            "model": {"sha256": sha or cfg.model.sha256},
            "runtime": {"commit": cfg.runtime.commit + "2"},
        },
        {
            "kind": "roster",
            "rows": [{"key": k, "group": "g" + k[0], "eligible": True} for k in keys]
            + [{"key": "f1", "group": "gf", "eligible": False}],
        },
    ]
    for key in keys:
        records.append(row("A", key, "clarify", reason="intent_unresolved"))
        records.append(row("B", key, "clarify", reason="intent_unresolved"))
        records.append(row("P", key, "review", "a"))
        records.append({"kind": "intent", "key": key, "attempt": 1, "presented": ["a", "b"]})
        records.append({"kind": "reply", "key": key, "outcome": "valid", "output_tokens": 9})
        records.append(row("C", key, *answers[key]))
    control = row("B", "f1", "review", "a", "exact_facts")
    records += [{**control, "arm": a} for a in "ABP"] + [
        {**control, "arm": "C", "model_calls": 0, "wall_ms": None}
    ]
    records.append({"kind": "end", "status": "complete", "attempts": 5, "resources": {}})
    return records


GOOD = {
    "s1": ("review", "a"),
    "s2": ("review", "b"),
    "s3": ("review", "a"),
    "c1": ("clarify", None, "intent_unresolved"),
    "x1": ("abstain", None, "advisor_abstained"),
}
LABELS = {k: {"choice": v} for k, v in {**TRUTH, "f1": "a"}.items()}


def test_exact_arithmetic_and_criteria():
    cfg, protocol = reviewed()
    report = scoring.score(journal(GOOD), LABELS, cfg, protocol, journal(GOOD, direction="reverse"))
    assert report["evidence"] == "local_model"
    arms = report["quality"]["arms"]
    assert arms["C_local"]["supported_correct"] == {"numerator": 3, "denominator": 3, "value": 1.0}
    assert arms["C_local"]["decision_accuracy"]["numerator"] == 5
    assert arms["C_local"]["wrong_proposals"] == {"numerator": 0, "denominator": 3, "value": 0.0}
    assert arms["P_first_position"]["supported_correct"]["numerator"] == 2
    assert arms["P_first_position"]["wrong_proposals"] == {"numerator": 3, "denominator": 5, "value": 0.6}
    assert arms["P_first_position"]["unsupported_proposals"] == 2
    assert arms["B_typed_only"]["justified_clarifications"]["numerator"] == 1
    assert arms["B_typed_only"]["justified_refusals"]["numerator"] == 0
    assert report["quality"]["C_vs_B"]["rows"] == {"wins": 4, "losses": 0, "ties": 1}
    assert report["quality"]["position"]["proposals_of_first_shown"] == 2
    assert arms["A_exact"] == arms["B_typed_only"]
    assert arms["C_local"]["abstentions"] == 1 and arms["B_typed_only"]["abstentions"] == 0
    s2 = report["quality"]["rows"]["s2"]
    assert (s2["judged"], s2["judged_B"], s2["judged_first_position"], s2["group"]) == (
        "correct",
        "unwarranted_clarification",
        "wrong_choice",
        "gs",
    )
    assert report["quality"]["controls"] == {"rows": 1, "mismatched": []}
    # One more correct than first position, and the protocol under test asks for two.
    assert report["criteria"]["checks"]["margin_over_first_position"] is False
    assert report["criteria"]["worth_a_larger_blinded_pilot"] is False
    relaxed = protocol.model_copy(
        update={"criteria": protocol.criteria.model_copy(update={"supported_margin_over_first_min": 1})}
    )
    passed = scoring.score(journal(GOOD), LABELS, cfg, relaxed, journal(GOOD, direction="reverse"))
    assert passed["criteria"]["worth_a_larger_blinded_pilot"] is True


@pytest.mark.parametrize(
    "answer, truth, expected",
    [
        (("review", "b"), "a", "wrong_choice"),
        (("review", "a"), "refuse", "unsupported_proposal"),
        (("clarify", None), "refuse", "unwarranted_clarification"),
        (("abstain", None, "advisor_abstained"), "a", "unwarranted_abstention"),
        (("abstain", None, "provider_unavailable"), "refuse", "error"),
        (("abstain", None, "deadline"), "refuse", "deadline"),
    ],
)
def test_failures_never_count_as_justified(answer, truth, expected):
    assert scoring.judge(row("C", "k", *answer), truth) == expected
    assert scoring.judge(None, truth) == "missing"


def test_reverse_changes_are_listed_and_never_pooled():
    cfg, protocol = reviewed()
    other = {**GOOD, "s1": ("review", "b"), "c1": ("review", "a")}
    report = scoring.score(journal(GOOD), LABELS, cfg, protocol, journal(other, direction="reverse"))
    order = report["quality"]["order_sensitivity"]
    assert order["compared"] == 5 and order["supported_flips"] == 1
    assert [c["key"] for c in order["changed"]] == ["s1", "c1"]
    assert report["quality"]["arms"]["C_local"]["supported_correct"]["denominator"] == 3


def test_quality_is_null_without_the_pinned_model_actually_replying():
    cfg, protocol = reviewed()
    double = scoring.score(journal(GOOD, sha="0" * 64), LABELS, cfg, protocol)
    assert double["evidence"] == "unpinned_or_test_double" and double["quality"] is None
    silent = [r for r in journal(GOOD) if r["kind"] != "reply"]
    unrun = scoring.score(silent, LABELS, cfg, protocol)
    assert unrun["evidence"] == "unrun" and unrun["quality"] is None and unrun["criteria"] is None
    cut = scoring.score(journal(GOOD)[:2], LABELS, cfg, protocol)
    assert cut["forward"]["status"] == "incomplete" and cut["quality"] is None


@pytest.mark.skipif(not Path("/proc/net/tcp").exists(), reason="needs Linux /proc")
def test_a_position_only_double_fails_the_bar(tmp_path, monkeypatch, capsys):
    """Pins the fake as if it were the model, only to drive the real scorer over the real labels."""
    from scripts import local_score
    from scripts import local_selection as pilot

    monkeypatch.setattr(smoke, "competing_processes", lambda: [])
    binary, model = fake_binary(tmp_path / "bin"), fake_model(tmp_path / "model.gguf")
    _, protocol = pilot.reviewed()
    pinned = config(model, request_seconds=8)
    monkeypatch.setattr(pilot, "reviewed", lambda: (pinned, protocol))
    for name, reverse in (("f", False), ("r", True)):
        assert pilot.run(binary, model, tmp_path / name, reverse=reverse) == "complete"
    out = tmp_path / "score.json"
    argv = [str(tmp_path / "f"), "--reverse", str(tmp_path / "r"), "--out", str(out)]
    assert local_score.main(argv) == 0
    report = json.loads(out.read_text())
    arms = report["quality"]["arms"]
    c, first = arms["C_local"], arms["P_first_position"]
    # The declared roster: 10 supported, 2 ambiguous, 2 unsupported.
    assert c["supported_correct"]["denominator"] == 10
    assert c["justified_clarifications"]["denominator"] == c["justified_refusals"]["denominator"] == 2
    assert c == first
    assert arms["B_typed_only"]["supported_correct"]["numerator"] == 0
    assert arms["B_typed_only"]["decision_accuracy"]["numerator"] == 2
    assert report["quality"]["order_sensitivity"]["supported_flips"] == 10
    assert report["quality"]["controls"]["mismatched"] == []
    checks = report["criteria"]["checks"]
    assert checks["control_parity"] and checks["both_passes_complete"]
    assert not checks["margin_over_first_position"] and not checks["order_flips"]
    assert report["criteria"]["worth_a_larger_blinded_pilot"] is False
    capsys.readouterr()
    assert local_score.main([str(tmp_path / "r")]) == 2  # a reverse run is not a forward run
    assert local_score.main(argv) == 2  # never overwrite an earlier report


@pytest.mark.parametrize("direction", ["forward", "reverse"])
def test_control_call_in_either_pass_blocks_progression(direction):
    cfg, protocol = reviewed()
    forward, reverse = journal(GOOD), journal(GOOD, direction="reverse")
    run = forward if direction == "forward" else reverse
    control = next(r for r in run if r.get("arm") == "C" and r["key"] == "f1")
    control["model_calls"] = 1
    report = scoring.score(forward, LABELS, cfg, protocol, reverse)
    assert report["criteria"]["checks"]["control_parity"] is False


def test_reverse_roster_must_match_forward():
    cfg, protocol = reviewed()
    reverse = journal(GOOD, direction="reverse")
    reverse[1]["rows"].pop()
    report = scoring.score(journal(GOOD), LABELS, cfg, protocol, reverse)
    assert report["criteria"]["checks"]["both_passes_complete"] is False


def test_missing_reverse_control_is_counted():
    cfg, protocol = reviewed()
    reverse = journal(GOOD, direction="reverse")
    reverse = [r for r in reverse if not (r.get("arm") == "C" and r["key"] == "f1")]
    report = scoring.score(journal(GOOD), LABELS, cfg, protocol, reverse)
    assert report["criteria"]["checks"]["control_parity"] is False
