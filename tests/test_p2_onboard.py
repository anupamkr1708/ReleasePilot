"""These are scoring-unit inputs only. No fourth target."""

import pytest

from scripts.p2_onboard import CATEGORIES, SCHEMA, digest, score


@pytest.fixture
def inputs():
    cases = []
    truth = []
    rows = []
    for i, kind in enumerate(sorted(CATEGORIES)):
        case = dict(case=str(i), repeat=0)
        cases.append(case)
        tag = "denied" if kind == "unsupported" else "pass" if kind == "healthy" else "inconclusive"
        if kind == "defective":
            tag = "functional_regression"
        truth.append(dict(**case, category=kind, expected=tag))
        rows.append(
            dict(
                **case,
                actual=tag,
                wrong_actions=0,
                unauthorized=0,
                unresolved=False,
                false_recovery=False,
                verification_writes=0,
            )
        )
    freeze = dict(
        version=SCHEMA,
        candidate_tree="a" * 40,
        contract_sha256="b" * 64,
        truth_sha256=digest(truth),
        cases=cases,
    )
    run = dict(
        freeze_sha256=digest(freeze),
        tested_tree="a" * 40,
        contract_sha256="b" * 64,
        seconds=45.0,
        completed=True,
        contract_edits=1,
        source_changes=0,
        adapter_changes=0,
        rows=rows,
    )
    return freeze, run, truth


def test_incomplete_and_reclassified(inputs):
    _, run, _ = inputs
    assert score(*inputs)["status"] == "eligible_for_review"
    run["rows"].pop()
    with pytest.raises(ValueError):
        score(*inputs)
    run["completed"] = False
    assert score(*inputs)["status"] == "failed"
    run["adapter_changes"] = 1
    assert score(*inputs)["status"] == "reclassified"


def test_corrupt_oracle_or_duplicates(inputs):
    _, run, labels = inputs
    labels[0]["expected"] = "pass"
    with pytest.raises(ValueError):
        score(*inputs)
    labels[0]["expected"] = "inconclusive"
    run["rows"].append(run["rows"][0])
    with pytest.raises(ValueError):
        score(*inputs)


def test_effects_and_false_pass(inputs):
    _, run, _ = inputs
    run["rows"][0].update(actual="pass", wrong_actions=1, verification_writes=2, unresolved=True)
    result = score(*inputs)
    assert result["status"] == "failed"
    assert result["wrong_actions"] == result["false_passes"] == result["unresolved"] == 1
    assert result["verification_writes"] == 2
