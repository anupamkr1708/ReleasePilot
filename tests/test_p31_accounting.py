"""Transport doubles only. No SDK client, key lookup or remote calls."""

import asyncio
import json
import multiprocessing
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from langgraph.errors import NodeCancelledError

from releasepilot.engine.errors import Refused
from releasepilot.planning.provider import Reply, invoke
from releasepilot.semantic.boundary import controlled, request_live, review
from releasepilot.semantic.ledger import Budget, Ledger
from scripts.p31_protocol import budget, manifest, static
from scripts.p31_review import prepare, submit


def limits(**options):
    return Budget(
        **(
            dict(
                experiment="test.v1",
                freeze="a" * 64,
                rows=("one", "two"),
                per_row=2,
                output=192,
                seconds=12.0,
                max_requests=4,
            )
            | options
        )
    )


def reserve(root, key, start, output):
    start.wait(45)
    try:
        Ledger(root, limits(max_requests=2)).reserve(key, "a" * 64)
        output.put("reserved")
    except Refused:
        output.put("refused")


def test_process_race(tmp_path):
    book = Ledger.provision(tmp_path / "book", limits(max_requests=2))
    ctx = multiprocessing.get_context("spawn")
    start = ctx.Event()
    output = ctx.Queue()
    workers = [
        ctx.Process(target=reserve, args=(book.file.parent, key, start, output)) for key in book.budget.rows
    ]
    for worker in workers:
        worker.start()
    start.set()
    try:
        assert sorted(output.get(timeout=75) for _ in workers) == ["refused", "reserved"]
    finally:
        for worker in workers:
            worker.join(20)
            if worker.is_alive():
                worker.terminate()
                worker.join()
    assert book.audit()["reserved_requests"] == 2


@pytest.mark.parametrize("point", ["reserved", "intent", "repair", "unknown", "retired"])
def test_never_reopen_after_interruption(tmp_path, point):
    root = tmp_path / "book"
    book = Ledger.provision(root, limits())
    book.reserve("one", "a" * 64)
    if point != "reserved":
        book.intent("one", "a" * 64, 1)
    if point == "repair":
        book.acknowledge("one", 1, 20, repair=True)
    if point == "unknown":
        book.acknowledge("one", 1, None)
    if point == "retired":
        book.retire("one")
    other = Ledger(root, limits())
    for key in ("one", "two"):
        with pytest.raises(Refused):
            other.reserve(key, "b" * 64)
    assert other.audit()["blocked"] == 1
    with pytest.raises(FileExistsError):
        Ledger.provision(root, limits())
    if point != "retired":
        other.retire("one")
    with pytest.raises(Refused):
        other.reserve("two", "d" * 64)


def test_rollback_and_invalid_state(tmp_path):
    book = Ledger.provision(tmp_path / "private", limits())
    with pytest.raises(RuntimeError), book.tx() as db:
        db.execute("INSERT INTO reservations VALUES ('one','code','reserved')")
        raise RuntimeError
    assert not book.audit()["reservations"]
    with closing(sqlite3.connect(book.file)) as db, db:
        db.execute("INSERT INTO reservations VALUES ('one','bad','closed')")
    with pytest.raises(Refused, match="invalid_account"):
        book.audit()


def test_duplicate_wrong_instance_quota(tmp_path):
    root = tmp_path / "private"
    with pytest.raises(Refused):
        Ledger(root.parent / "absent", limits())
    book = Ledger.provision(root, limits(max_requests=2))
    for other in (
        limits(),
        limits(max_requests=2, freeze="c" * 64),
        limits(max_requests=2, experiment="other"),
    ):
        with pytest.raises(Refused):
            Ledger(root, other).audit()
    with pytest.raises(Refused):
        book.reserve("alias", "a" * 64)
    book.reserve("one", "a" * 64)
    with pytest.raises(Refused):
        book.intent("one", "b" * 64, 1)
    book.intent("one", "a" * 64, 1)
    with pytest.raises(Refused):
        book.acknowledge("one", 1, None, repair=True)
    book.acknowledge("one", 1, 6)
    for key in ("one", "two"):
        with pytest.raises(Refused):
            book.reserve(key, "b" * 64)
    with pytest.raises(Refused):
        book.intent("one", "a" * 64, 2)
    assert book.audit()["measured_tokens"] == 6


class Double:
    def __init__(self, *responses):
        self.messages = []
        self.responses = iter(responses)

    async def __call__(self, message):
        data = json.loads(message)
        self.messages.append(data)
        rule = next(self.responses)
        if rule == "cancel":
            raise asyncio.CancelledError
        if rule == "slow":
            await asyncio.sleep(5)
        if rule == "timeout":
            raise TimeoutError
        if rule in ("quota", "outage"):
            raise RuntimeError(rule)
        if rule in ("missing", "missing_valid"):
            return Reply(content="{" if rule == "missing" else '{"decision":"clarify","ranking":[]}')
        if rule == "malformed":
            return Reply(content="{", tokens=9)
        if rule in ("abstain", "clarify"):
            return Reply(content=json.dumps(dict(decision=rule, ranking=[])), tokens=9)
        alias = self.messages[0 if rule == "old" else -1]["alternatives"][0 if rule == "first" else -1]["id"]
        if rule == "invented":
            alias = "absent"
        return Reply(content=json.dumps(dict(decision="propose", ranking=[alias])), tokens=10)


def setup_case(tmp_path, seconds=12.0):
    case = next(c for c in manifest().cases if c.category == "near")
    path, catalog = static(case)
    book = Ledger.provision(tmp_path / "book", limits(seconds=seconds))
    permit, _ = review(catalog, case.goal, book.budget, "one")
    return (path, catalog, case.goal, book, permit)


@pytest.mark.parametrize(
    "steps,status,n",
    [
        (["valid"], "review", 1),
        (["clarify"], "clarify", 1),
        (["abstain"], "abstain", 1),
        (["malformed", "valid"], "review", 2),
        (["malformed", "malformed"], "abstain", 2),
        (["malformed", "old"], "abstain", 2),
        (["invented"], "abstain", 1),
        (["missing", "valid"], "abstain", 1),
        (["missing_valid"], "abstain", 1),
        (["quota"], "abstain", 1),
        (["outage"], "abstain", 1),
        (["timeout"], "abstain", 1),
    ],
)
def test_real_graph_controlled(tmp_path, steps, status, n):
    args = setup_case(tmp_path)
    path, c, goal, book, p = args
    send = Double(*steps)
    plan = asyncio.run(controlled(*args, lambda: p.pin, send))
    audit = book.audit()
    assert plan.status == status and len(send.messages) == audit["attempts"] == n
    if steps[0] in ("missing", "missing_valid", "quota", "outage", "timeout"):
        assert audit["unknown_usage"] == audit["blocked"] == 1
        assert audit["acknowledged"] == int(steps[0].startswith("missing"))
    if n == 2:
        assert send.messages[1]["schema_correction"]
        assert audit["measured_tokens"] == 9 + (9 if steps[1] == "malformed" else 10)
    raw = json.dumps(send.messages)
    assert all(
        s not in raw for s in (p.slot + "-private", p.pin, c.pin, "http", "sqlite", "grant", "folio-one")
    )
    assert goal.objective.encode() not in book.file.read_bytes()
    assert path.is_file()


def test_changed_review_before_second_dispatch(tmp_path):
    args = setup_case(tmp_path)
    send = Double("malformed", "valid")

    def confirm():
        return args[-1].pin if not send.messages else "f" * 64

    assert not asyncio.run(controlled(*args, confirm, send)).proposal
    assert len(send.messages) == 1 and args[-2].audit()["blocked"] == 1


def test_cancel_and_deadline(tmp_path):
    args = setup_case(tmp_path)
    with pytest.raises(NodeCancelledError):
        asyncio.run(controlled(*args, lambda: args[-1].pin, Double("cancel")))
    assert args[-2].audit()["uncertain"] == 1
    slow = setup_case(tmp_path / "next", 1.5)
    with pytest.raises(TimeoutError):
        asyncio.run(controlled(*slow, lambda: slow[-1].pin, Double("slow")))
    assert slow[-2].audit()["attempts"] == 1


def test_operator_binding_and_disabled_live(tmp_path):
    b = asyncio.run(budget())
    case = next(c for c in manifest().cases if c.key == b.rows[0])
    path, c = static(case)
    preview = asyncio.run(prepare(path, c, case.goal, case.key, catalog_review=c.pin))
    permit = preview.permit
    for name in type(permit).model_fields:
        changed = permit.model_dump()
        changed[name] = "other" if isinstance(changed[name], str) else 999
        from releasepilot.engine.permissions import digest

        assert digest(changed) != permit.pin
    with pytest.raises(Refused, match="owner_review"):
        request_live(permit, owner_digest="0" * 64)
    with pytest.raises(Refused, match="live_disabled"):
        asyncio.run(submit(path, c, case.goal, permit, owner_digest=permit.pin))
    with pytest.raises(Refused):
        asyncio.run(prepare(path, c, case.goal, b.rows[1], catalog_review=c.pin))
    with pytest.raises(Refused):
        asyncio.run(prepare(path, c, case.goal, case.key, catalog_review="b" * 64))
    assert not list(tmp_path.iterdir())


def test_locked_projection_no_sdk(tmp_path):
    args = setup_case(tmp_path)

    class Fake:
        def bind(self, **kw):
            assert kw == dict(max_tokens=192, response_format={"type": "json_object"})
            return self

        async def ainvoke(self, data, config):
            assert config == {"callbacks": []} and data[0][0] == "system"
            return SimpleNamespace(content="{", usage_metadata=None)

    seen = []

    async def fake(message):
        seen.append(1)
        return await invoke(lambda name: Fake(), message)

    assert not asyncio.run(controlled(*args, lambda: args[-1].pin, fake)).proposal
    assert len(seen) == 1
