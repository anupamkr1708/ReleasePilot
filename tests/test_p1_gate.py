"""Gate challenges use a real disposable HTTP journey, including a healthy future trial."""

import asyncio
import json
from copy import deepcopy

import pytest

from scripts import evaluate_p1 as gate


def test_required_pairs():
    plan = gate.manifest()
    assert len(gate.pairs("chromium")) == 18 and len(gate.pairs("offline")) == 16
    rows = [dict(case=k, repeat=i) for k, i in gate.pairs("chromium")]
    for bad in (
        rows[:-1],
        [*rows, rows[0]],
        [*rows, dict(case="new", repeat=0)],
        [r for r in rows if r["case"] != "standard"],
        [r for r in rows if r["repeat"] == 0],
    ):
        with pytest.raises(ValueError, match="coverage"):
            gate.report(bad, "chromium", "trial", plan)
    with pytest.raises(ValueError, match="incomplete"):
        gate.broad([])


def test_aggregator_rechecks_raw(tmp_path, monkeypatch):
    directory = tmp_path / "tier"
    monkeypatch.setattr(gate, "pairs", lambda tier: [("stock-defect", 0), ("stock-clean", 0)])
    asyncio.run(gate.run(directory, "offline"))
    rows = gate.read_rows(directory / "private.jsonl")
    batch = (directory / "batch").read_text()
    plan = gate.manifest()
    summary = gate.report(rows, "offline", batch, plan)
    assert summary["future_passes"]["value"] == 1 and summary["f1"]["value"] == 1
    for corrupt in [
        lambda r: r.update(recovery="succeeded"),
        lambda r: r["reconciliation"].update(operation_id="other"),
        lambda r: r["phases"][-1]["after"].update(count=2),
        lambda r: r["phases"][-1]["before"].update(posts=3),
        lambda r: r["phases"].pop(),
        lambda r: r.update(schema="unknown"),
        lambda r: r.update(manifest="stale"),
        lambda r: r.update(tier="chromium"),
        lambda r: r.update(batch="stale"),
        lambda r: r["future"].update(actual="inconclusive"),
        lambda r: r["future"].update(run_id=r["run_id"]),
    ]:
        copy = deepcopy(rows)
        corrupt(copy[0])
        with pytest.raises(ValueError):
            gate.report(copy, "offline", batch, plan)
    summary["coverage"]["denominator"] += 1
    (directory / "evaluation.json").write_text(json.dumps(summary))
    with pytest.raises(ValueError, match="corrupt"):
        gate.check(directory, "offline")
