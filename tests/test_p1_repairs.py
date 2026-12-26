"""Dispatch safety across process and filesystem boundaries."""

import json
import multiprocessing
import shutil
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace

import pytest
from filelock import FileLock

from releasepilot.engine import remediation, store
from releasepilot.engine.errors import Refused
from releasepilot.engine.service import canonical_digest

from .engine_support import run
from .test_engine_service import approve, refused, rules


@pytest.mark.parametrize("claim", [False, True])
def test_expiry_at_write_lock(proposed, monkeypatch, claim):
    s, r, report = proposed
    rid = report["run_id"]
    if claim:
        approve(s, report)
    end = report["proposal"]["expires_at"]
    clock = SimpleNamespace(time=lambda: end - 1)
    monkeypatch.setattr(store, "time", clock)
    transaction = s.store.transaction

    @contextmanager
    def delayed():
        with transaction() as db:
            clock.time = lambda: end
            yield db

    monkeypatch.setattr(s.store, "transaction", delayed)
    old, new = ("approved", "claimed") if claim else ("proposed", "approved")
    refused("approval_expired", lambda: s.store.transition(rid, old, new))
    event = s.store.history(rid)[-1]
    assert event["to_state"] == "expired" and datetime.fromisoformat(
        event["at"]
    ).timestamp() == pytest.approx(end, abs=1e-5, rel=0)
    assert rules(r) == 2


def _race(directory, rid, barrier, results):
    db = store.Store(directory)
    barrier.wait(timeout=20)
    try:
        db.transition(rid, "approved", "claimed")
    except Refused as exc:
        results.put(exc.code)
    else:
        results.put("claimed")


def test_process_claim(proposed):
    s, r, report = proposed
    rid = report["run_id"]
    approve(s, report)
    ctx = multiprocessing.get_context("spawn")
    barrier, results = ctx.Barrier(2), ctx.Queue()
    children = [ctx.Process(target=_race, args=(s.store.directory, rid, barrier, results)) for _ in range(2)]
    for child in children:
        child.start()
    for child in children:
        child.join(30)
        assert child.exitcode == 0
    assert sorted(results.get(timeout=2) for _ in children) == ["claimed", "state_conflict"]
    assert [e["to_state"] for e in s.store.history(rid)] == ["proposed", "approved", "claimed"]
    assert rules(r) == 2


def test_stale_after_workspace_wait(proposed, monkeypatch):
    s, r, report = proposed
    approve(s, report)
    acquire = FileLock.acquire

    def wait(lock, *args, **kwargs):
        result = acquire(lock, *args, **kwargs)
        if "workspace-" in lock.lock_file:
            monkeypatch.setattr(
                remediation, "time", SimpleNamespace(time=lambda: report["proposal"]["expires_at"])
            )
        return result

    monkeypatch.setattr(FileLock, "acquire", wait)
    rid = report["run_id"]
    run(s.execute(rid))
    op = s.store.operation(rid)
    assert op["state"] == "not_executed" and op["receipt"]["refused"] == "approval_expired"
    assert rules(r) == 2 and not list(r.workspace.glob(".rp-*"))


@pytest.mark.parametrize("phase", ["decision", "execution", "observation"])
def test_identical_replacement_workspace(proposed, phase):
    s, r, report = proposed
    rid = report["run_id"]
    if phase != "decision":
        approve(s, report)
    if phase == "observation":
        s.store.transition(rid, "approved", "claimed")
    original = r.workspace.rename(r.workspace.with_name("old-root"))
    shutil.copytree(original, r.workspace)
    if phase == "observation":
        s.reconcile(rid)
        assert s.store.operation(rid)["receipt"]["observed"] == "unreadable"
        assert s.store.operation(rid)["state"] == "unconfirmed"
    else:
        with pytest.raises(Refused):
            approve(s, report) if phase == "decision" else run(s.execute(rid))
        assert s.store.operation(rid)["state"] == "invalidated"
    assert (
        rules(r) == 2 and (original / "rules.json").read_bytes() == (r.workspace / "rules.json").read_bytes()
    )


def test_legacy_plan_requires_new_review(proposed):
    s, r, report = proposed
    rid = report["run_id"]
    body = s.store.operation(rid)["body"]
    del body["plan"]["resource"]
    new = canonical_digest(body)
    with s.store.transaction() as db:
        db.execute("UPDATE operations SET body=?,digest=?", (json.dumps(body), new))
    refused("binding_missing", lambda: s.approve(rid, new, "op"))
    assert rules(r) == 2 and s.store.operation(rid)["state"] == "invalidated"


def test_lost_replacement_ack(proposed, monkeypatch):
    s, r, report = proposed
    approve(s, report)
    rid = report["run_id"]
    replace = remediation._replace
    actions = []

    def lost(*args):
        actions.append(replace(*args))
        raise OSError

    monkeypatch.setattr(remediation, "_replace", lost)
    run(s.execute(rid))
    run(s.reverify(rid))
    refused("not_approved", lambda: run(s.execute(rid)))
    op = s.store.operation(rid)
    assert op["state"] == "unconfirmed" and op["receipt"]["observed"] == "artifact"
    assert rules(r) == 1 and len(actions) == 1


@pytest.mark.parametrize("change", ["base", "artifact", "revision", "missing"])
def test_dispatch_after_stage_revalidates(proposed, monkeypatch, change):
    s, r, d = proposed
    approve(s, d)
    original = remediation._replace

    def race(path, data, authorize):
        def late():
            if change == "revision":
                doc = json.loads(r.profile.read_text())
                doc["target"]["instance"] = "other"
                r.profile.write_text(json.dumps(doc))
            elif change == "base":
                path.write_text('{"units_multiplier":9}')
            elif change == "missing":
                r.profile.unlink()
            else:
                (r.profile.parent / "reviewed/rules.json").write_bytes(b"changed")
            return authorize()

        return original(path, data, late)

    monkeypatch.setattr(remediation, "_replace", race)
    result = run(s.execute(d["run_id"]))
    assert result["approval"]["state"] == "not_executed"
    assert "refused" in result["receipt"] and rules(r) == (9 if change == "base" else 2)
    assert r.boundary.attempts == 1


def test_audit_times_and_action(proposed):
    s, r, d = proposed
    approve(s, d)
    result = run(s.execute(d["run_id"]))
    history = result["approval"]["history"]
    times = [
        datetime.fromisoformat(x)
        for x in [history[1]["at"], history[2]["at"], result["receipt"]["dispatched_at"], history[3]["at"]]
    ]
    assert times == sorted(times) and result["approval"]["decided_at"] == history[1]["at"]
    assert rules(r) == 1 and r.boundary.attempts == 1
