"""Disposable reviewed factories. Only RP_REQUIRE_BROWSER=1 enables real dispatch."""

import asyncio
import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager

import pytest
from langgraph.errors import NodeCancelledError

from releasepilot.engine.errors import Refused
from releasepilot.engine.service import Service
from releasepilot.planning.contracts import Goal
from releasepilot.planning.execution import Desk, Outcome, explain
from releasepilot.planning.graph import preview
from releasepilot.planning.provider import Reply
from scripts.p3_evaluate import fixture
from tests.test_p22_hosted import rows

browser = pytest.mark.skipif(os.getenv("RP_REQUIRE_BROWSER") != "1", reason="requires pinned Chromium worker")


class PickLast:
    async def ask(self, message):
        choice = json.loads(message)["alternatives"][-1]
        return Reply(content=json.dumps(dict(decision="propose", ranking=[choice["id"]])))


@contextmanager
def ready(tmp, school=False, fault="", ttl=60, semantic=False):
    scope = dict(
        target="places" if school else "prints",
        operation="enroll" if school else "accession",
        effect="test_write",
    )
    goal = scope | (
        dict(objective="Choose a reviewed alternative")
        if semantic
        else dict(prefer=[dict(name="hours" if school else "fee", direction="min")])
    )
    with fixture(tmp, dict(goal=goal, reverse=False, fault=fault)) as (g, path, s, c, objective):
        plan = asyncio.run(
            preview(path, c, objective, review=c.pin, advisor=PickLast() if semantic else None)
        )
        desk = Desk(s)
        pin = desk.register(path, c, objective, plan, review=c.pin)
        p = plan.proposal
        gid = g.authorize(s.store, path, p.scenario, review=c.contract, ttl=ttl)
        yield desk, (path, c, objective, p), dict(owner=g, confirmed=pin, grant_id=gid), plan


def submit(desk, args, kwargs):
    return asyncio.run(desk.execute(*args, **kwargs))


@pytest.mark.parametrize(
    "action",
    [
        "never",
        "reject",
        "revoke",
        "catalog",
        "argument",
        "digest",
        "goal",
        "owner",
        "storage",
        "grant",
        "expire",
        "duplicate",
        "contract",
    ],
)
def test_no_contact(tmp_path, action):
    with ready(tmp_path, ttl=0.5 if action == "expire" else 60) as (desk, args, k, plan):
        path, c, goal, p = args
        owner = k["owner"]
        pin = k["confirmed"]
        if action == "reject":
            desk.reject(pin)
            with pytest.raises(Refused):
                desk.approve(*args, **k)
        elif action != "never":
            desk.approve(*args, **k)
            if action == "revoke":
                desk.reject(pin)
            if action == "duplicate":
                with pytest.raises(Refused):
                    desk.register(path, c, goal, plan, review=c.pin)
                with pytest.raises(Refused):
                    desk.approve(*args, **k)
                desk.reject(pin)
            if action == "contract":
                path.write_bytes(path.read_bytes() + b" ")
            if action == "storage":
                storage = tmp_path / "data/records.sqlite"
                storage.rename(storage.with_suffix(".original"))
                storage.write_bytes(b"")
            if action == "owner":
                k["owner"] = None
            if action == "digest":
                k["confirmed"] = "0" * 64
            if action == "argument":
                args = (path, c, goal, p.model_copy(update={"arguments_sha": "f" * 64}))
            if action == "catalog":
                args = (path, c.model_copy(update={"entries": c.entries[::-1]}), goal, p)
            if action == "goal":
                args = (path, c, Goal(target="prints", operation="accession", effect="test_write"), p)
            if action == "grant":
                k["grant_id"] = "absent"
            if action == "expire":
                time.sleep(0.6)
        with pytest.raises(Refused):
            submit(Desk(desk.service), args, k)
        assert owner.attempts == owner.reads == 0 and not desk.service.store.pending()
        with pytest.raises(Refused):
            desk.observe(pin)


def test_owner_disappears(tmp_path):
    with ready(tmp_path) as (desk, args, k, _):
        desk.approve(*args, **k)
    with pytest.raises(Refused):
        submit(desk, args, k)
    assert k["owner"].attempts == 0


def test_unbound_interruption(tmp_path, monkeypatch):
    with ready(tmp_path) as (desk, args, k, _):
        desk.approve(*args, **k)

        async def stop(*a, **kw):
            raise asyncio.CancelledError

        monkeypatch.setattr(desk.service, "verify", stop)
        with pytest.raises(NodeCancelledError):
            submit(desk, args, k)
        with pytest.raises(Refused, match="decision_closed"):
            submit(Desk(desk.service), args, k)
        with pytest.raises(Refused, match="unbound_start"):
            desk.observe(k["confirmed"])
        assert k["owner"].attempts == 0


@browser
@pytest.mark.parametrize(
    "school,fault,expected",
    [
        (False, "", "pass"),
        (True, "", "pass"),
        (True, "duplicate", "functional_regression"),
        (False, "lost", "inconclusive"),
    ],
)
def test_resume_bound_and_evidence(tmp_path, school, fault, expected):
    with ready(tmp_path, school, fault, semantic=True) as (desk, args, k, plan):
        assert plan.source == "controlled" and plan.calls == 1
        desk.approve(*args, **k)
        result = submit(Desk(desk.service), args, k)
        assert result.historical == expected and not result.hypotheses
        assert [e.phase for e in result.events] == ["journal", "execute", "assess", "report"]
        if fault == "duplicate":
            assert "ev_" in result.discrepancies[0]
        if not fault:
            assert result.verified and not result.discrepancies
        if fault == "lost":
            assert result.missing
        with pytest.raises(Refused):
            submit(desk, args, k)
        before = rows(tmp_path, args[2].target)
        assert k["owner"].attempts == len(before) == 1
        assert k["grant_id"].encode() not in desk.file.read_bytes()
    restarted = Desk(Service(desk.service.store.directory, environ=desk.service.environ))
    observation = restarted.observe(k["confirmed"])
    assert observation.historical == expected and observation.original
    assert before == rows(tmp_path, args[2].target)
    if not fault and not school:
        with closing(sqlite3.connect(tmp_path / "data/records.sqlite")) as db, db:
            db.execute("UPDATE prints SET state='changed'")
        changed = rows(tmp_path, "prints")
        again = restarted.observe(k["confirmed"])
        assert again.original != "pass" and again.historical == "pass"
        assert rows(tmp_path, "prints") == changed and k["owner"].attempts == 1


@browser
@pytest.mark.parametrize("mode", ["race", "cancel", "lost_ack"])
def test_no_redispatch(tmp_path, mode, monkeypatch):
    with ready(tmp_path, fault="pause" if mode == "cancel" else "") as (desk, args, k, _):
        desk.approve(*args, **k)
        owner = k["owner"]

        async def race():
            return await asyncio.gather(
                *(Desk(desk.service).execute(*args, **k) for _ in range(2)), return_exceptions=True
            )

        async def cancel():
            task = asyncio.create_task(desk.execute(*args, **k))
            async with asyncio.timeout(22):
                while not rows(tmp_path, "prints"):
                    await asyncio.sleep(0.01)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

        if mode == "race":
            results = asyncio.run(race())
            assert sum(isinstance(x, Outcome) for x in results) == 1
            assert sum(isinstance(x, Refused) for x in results) == 1
        elif mode == "cancel":
            asyncio.run(cancel())
        else:

            def lost(*a):
                raise ConnectionError

            monkeypatch.setattr(desk, "_record", lost)
            with pytest.raises(ConnectionError):
                submit(desk, args, k)
        with pytest.raises(Refused):
            submit(desk, args, k)
        seen = Desk(desk.service).observe(k["confirmed"])
        assert seen.original and owner.admitted == owner.attempts == len(rows(tmp_path, "prints")) == 1


def test_no_unlinked_evidence():
    doc = dict(
        run_id="00000000-0000-0000-0000-000000000001",
        historical_verdict="inconclusive",
        reason_code="interrupted",
        write_uncertain=True,
        dispatch_outcome="unknown",
        writes_dispatched=None,
        recovery=None,
        assertions=[dict(id="private", evidence="x", result="failed", evidence_id="ev_BAD")],
        evidence=[dict(ref="x", evidence_id="ev_BAD")],
    )
    result = explain(doc)
    assert result.missing and not result.discrepancies and "private" not in result.model_dump_json()
