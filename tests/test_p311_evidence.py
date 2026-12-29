import asyncio
import json
import os
import sqlite3
from contextlib import closing

import pytest
from pydantic import ValidationError

from releasepilot.engine.errors import Refused
from scripts.p311_evidence import ingest, provision, record
from scripts.p311_protocol import Batch, Roster, budget, roster, schedule
from scripts.p311_run import dry, trial
from scripts.p311_score import gate, score


@pytest.fixture(scope="module")
def budget_spec():
    return asyncio.run(budget())


def test_dry_and_duplicate(monkeypatch, budget_spec):
    async def denied(*args, **kwargs):
        raise AssertionError("dry run launched worker")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", denied)
    b = asyncio.run(dry())
    assert b["max_requests"] == len(budget_spec.rows) * 2
    assert (
        b["max_output_tokens"] == b["max_requests"] * 192 and not b["authorized"] and not b["live_requests"]
    )
    r = roster()
    assert schedule(r) == schedule(r)
    with pytest.raises(ValidationError):
        Roster.model_validate(r.model_dump() | dict(rows=(r.rows[0], r.rows[0])))


@pytest.mark.parametrize("state", ["pending", "incomplete", "uncertain"])
def test_interrupted_and_reissue(tmp_path, budget_spec, state):
    root = tmp_path / "trial"
    book, batch = provision(root, budget_spec)
    index = next(i for i, s in enumerate(batch.slots) if s.arm == "C-controlled")
    slot = batch.slots[index]
    pending = slot.model_copy(update=dict(state="pending"))
    newer = record(book, batch, index, pending)
    with pytest.raises(Refused):
        record(book, batch, index, pending)
    if state != "pending":
        record(book, newer, index, slot.model_copy(update=dict(state=state)))
    report = score(asyncio.run(ingest(root, root / "batch.json")))
    assert report["arms"]["C-controlled"]["states"][state] == 1
    assert report["arms"]["C-live"]["descriptive"] is None and not any(report["paired"].values())
    with pytest.raises(Refused, match="incomplete"):
        gate(report)
    with pytest.raises(FileExistsError):
        provision(root, budget_spec)


def test_claims_not_authority(tmp_path, budget_spec):
    root = tmp_path / "trial"
    book, batch = provision(root, budget_spec)
    _, other = provision(tmp_path / "other", budget_spec)
    path = tmp_path / "claim.json"
    first, *tail = batch.slots
    for invalid in (
        batch.model_copy(update=dict(run=other.run)),
        batch.model_copy(update=dict(freeze="0" * 64)),
        *(
            batch.model_copy(update=dict(slots=slots))
            for slots in (
                tuple(tail),
                (*tail, first, first),
                (tail[0], *tail),
                (first.model_copy(update=dict(arm=tail[0].arm)), *tail),
                (first.model_copy(update=dict(state="complete")), *tail),
            )
        ),
    ):
        path.write_text(invalid.model_dump_json())
        with pytest.raises(Refused):
            asyncio.run(ingest(root, path))
    path.write_text('{"run":"fake",' + batch.model_dump_json()[1:])
    with pytest.raises(ValueError, match="duplicate"):
        asyncio.run(ingest(root, path))
    with pytest.raises(ValidationError):
        Batch.model_validate_json(batch.model_dump_json().replace("rp.isolated.v1", "future"))
    book.reserve(budget_spec.rows[0], "extra")
    with pytest.raises(Refused, match="extra_accounting"):
        asyncio.run(ingest(root, root / "batch.json"))


@pytest.mark.skipif(os.getenv("RP_REQUIRE_BROWSER") != "1", reason="requires pinned Chromium worker")
@pytest.mark.parametrize("oracle", ["accession", "registration"])
def test_real_controlled_and_tamper(tmp_path, budget_spec, oracle):
    root = tmp_path / "trial"
    case = next(r for r in roster().rows if r.oracle == oracle and r.key in budget_spec.rows)
    book, batch = provision(root, budget_spec)
    index = next(i for i, s in enumerate(batch.slots) if s.arm == "C-controlled" and s.key == case.key)
    slot = batch.slots[index]
    folder = root / slot.arm / slot.key
    batch = record(book, batch, index, slot.model_copy(update=dict(state="pending")))
    reviewer = (lambda plan: (plan.proposal.pin, True)) if oracle == "registration" else None
    result, proof = asyncio.run(trial(folder, case, slot, book, reviewer=reviewer))
    assert proof.decision.authority == ("operator" if reviewer else "synthetic")
    assert result.receipt and result.verdict == "pass" and len(result.advice) == 2
    assert result.dispatches == result.attempts == result.admissions == 1 and not result.replays
    assert proof.original.run == proof.observed.run
    batch = record(book, batch, index, slot.model_copy(update=dict(state="complete", result=result)), proof)
    submitted = root / "batch.json"
    report = score(asyncio.run(ingest(root, submitted)))
    assert report["paired"]["C-controlled_vs_B"] is None
    assert report["arms"]["C-controlled"]["observed"] == 1
    for key, value in (("arm", "C-live"), ("receipt", "a" * 64), ("state", "withheld")):
        altered = json.loads(batch.model_dump_json())
        altered["slots"][index][key] = value
        forged = tmp_path / "altered.json"
        forged.write_text(json.dumps(altered))
        with pytest.raises(Refused):
            asyncio.run(ingest(root, forged))
    with book.tx() as db:
        db.execute("UPDATE attempts SET tokens=tokens+1 WHERE n=1")
    with pytest.raises(Refused, match="accounting_mismatch"):
        asyncio.run(ingest(root, submitted))
    with book.tx() as db:
        db.execute("UPDATE attempts SET tokens=tokens-1 WHERE n=1")
    original = folder / "original.json"
    original.write_text(proof.original.model_copy(update=dict(writes=2)).model_dump_json())
    with pytest.raises(Refused, match="original_changed"):
        asyncio.run(ingest(root, submitted))
    original.write_text(proof.original.model_dump_json())
    with closing(sqlite3.connect(folder / "state/engine.sqlite")) as db, db:
        db.execute("UPDATE permissions SET spent=NULL")
    with pytest.raises(Refused, match="evidence_changed"):
        asyncio.run(ingest(root, submitted))
