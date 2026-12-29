import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from langgraph.errors import NodeCancelledError
from pydantic import ValidationError

from releasepilot.engine.errors import Refused
from releasepilot.experiment import ipc
from releasepilot.experiment.worker import respond
from releasepilot.planning.graph import candidates
from releasepilot.planning.provider import prompt
from releasepilot.semantic.boundary import review
from releasepilot.semantic.ledger import Ledger
from scripts.p311_protocol import Operator, budget, consent, plan_for, roster, static


@pytest.fixture(scope="module")
def objective():
    b = asyncio.run(budget())
    case = next(r for r in roster().rows if r.key in b.rows)
    path, c = static(case)
    permit = consent(c, case, b)
    return b, case, path, c, permit


def message(case, c):
    options = {f"c{i:016x}": c.entry(sid).card for i, sid in enumerate(candidates(c, case.goal), 1)}
    return prompt(case.goal.objective, options, False)


@pytest.mark.parametrize(
    ("mode", "reason", "event", "blocked"),
    [
        ("first", "semantic_proposal", "valid", 0),
        ("clarify", "intent_unresolved", "valid", 0),
        ("abstain", "advisor_abstained", "valid", 0),
        ("repair", "semantic_proposal", "valid", 0),
        ("canary", "semantic_proposal", "valid", 0),
        ("stale", "unknown_choice", "unknown_choice", 0),
        ("missing", "provider_unavailable", "missing_usage", 1),
        ("quota", "provider_unavailable", "quota", 1),
        ("crash", "provider_unavailable", "interrupted", 1),
        ("large", "provider_unavailable", "interrupted", 1),
        ("outage", "provider_unavailable", "outage", 1),
    ],
)
def test_actual_process(tmp_path, objective, mode, reason, event, blocked, monkeypatch):
    b, case, path, c, p = objective
    monkeypatch.setenv("RP_TEST_CANARY", "synthetic-secret")
    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    book = Ledger.provision(tmp_path / "private", b)
    seen = []
    original = ipc.exchange

    async def inspect(data, mode, deadline, authorized):
        assert book.audit()["uncertain"] == 1
        assert b"synthetic-secret" not in data and str(tmp_path).encode() not in data
        packet = json.loads(data)
        assert set(packet) == {"schema", "model", "instructions", "temperature", "limit", "message"}
        assert packet["message"]["objective"] == case.goal.objective
        aliases = {x["id"] for x in packet["message"]["alternatives"]}
        assert not any(a & aliases for a in seen)
        seen.append(aliases)
        return await original(data, mode, deadline, authorized)

    monkeypatch.setattr(ipc, "exchange", inspect)
    plan, events = asyncio.run(plan_for(path, c, case, "C-controlled", book, p, lambda: p.pin, mode=mode))
    assert plan.reason == reason and events[-1].outcome == event
    assert book.audit()["blocked"] == blocked
    assert len(seen) == len(events) == book.audit()["attempts"] == 1 + (mode == "repair")
    if mode == "missing":
        assert book.audit()["unknown_usage"] == book.audit()["acknowledged"] == 1
    if blocked:
        with pytest.raises(Refused):
            Ledger(book.file.parent, b).reserve(b.rows[-1], "other")
    if plan.proposal:
        operator = Operator(case, c)
        for value in (True, False):
            decision = operator.decide(plan, confirmed=plan.proposal.pin, accept=value, synthetic=False)
            assert decision.action == ("accept" if value else "reject") and decision.authority == "operator"
        with pytest.raises(ValueError):
            operator.decide(plan, confirmed="changed", accept=True, synthetic=False)
    else:
        assert not plan.proposal


def test_concurrent_final_slot_and_restart(tmp_path, objective):
    b, *_ = objective
    b = b.model_copy(update={"max_requests": 2})
    book = Ledger.provision(tmp_path / "private", b)

    def reserve(key):
        try:
            Ledger(book.file.parent, b).reserve(key, key)
        except Refused:
            return 0
        return 1

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(reserve, b.rows[:2])) == 1
    assert book.audit()["reserved_requests"] == 2
    with pytest.raises(FileExistsError):
        Ledger.provision(book.file.parent, b)
    with pytest.raises(Refused):
        Ledger(book.file.parent, b.model_copy(update={"experiment": "alternate"})).audit()


@pytest.mark.parametrize("phase", ["reserved", "intent", "after_send", "before_ack"])
def test_interruption_never_redispatches(tmp_path, objective, phase, monkeypatch):
    b, case, path, c, p = objective
    book = Ledger.provision(tmp_path / "private", b)
    if phase == "reserved":
        book.reserve(case.key, p.pin)
    elif phase == "intent":
        book.reserve(case.key, p.pin)
        book.intent(case.key, p.pin, 1)
    else:
        original = ipc.exchange

        async def interrupt(*args):
            await original(*args)
            raise asyncio.CancelledError

        def stop(*args, **kw):
            raise asyncio.CancelledError

        if phase == "before_ack":
            monkeypatch.setattr(book, "acknowledge", stop)
        else:
            monkeypatch.setattr(ipc, "exchange", interrupt)
        with pytest.raises(NodeCancelledError):
            asyncio.run(plan_for(path, c, case, "C-controlled", book, p, lambda: p.pin))
    reopened = Ledger(book.file.parent, b)
    assert reopened.audit()["blocked"] == 1 and reopened.audit()["uncertain"] == int(phase != "reserved")
    for key in (case.key, b.rows[-1]):
        with pytest.raises(Refused):
            reopened.reserve(key, "another")


def test_live_denied_even_with_exact_digest(objective, monkeypatch):
    b, case, _, c, p = objective
    live, _ = review(c, case.goal, b, case.key, live=True)
    monkeypatch.setenv("GROQ_API_KEY", "synthetic-canary")
    for permit in (p, live):
        with pytest.raises(Refused):
            ipc.locked_policy(permit, permit.pin)
    request = ipc.groq_projection(message(case, c), live, time.perf_counter() + 3)
    assert request["max_retries"] == 0 and request["callbacks"] == [] and request["max_tokens"] == 192
    with pytest.raises(Refused):
        ipc.groq_projection(message(case, c), p, time.perf_counter() + 3)
    with pytest.raises(Refused, match="provider_policy"):
        altered = json.loads(message(case, c))
        altered["objective"] = "Unreviewed operation"
        ipc.groq_projection(json.dumps(altered, separators=(",", ":")), live, time.perf_counter() + 3)
    raw = SimpleNamespace(
        content="{}",
        usage_metadata=dict(
            input_tokens=2, output_tokens=4, total_tokens=6, output_token_details={"reasoning": 1}
        ),
    )
    assert ipc.groq_frame(raw).usage.reasoning_tokens == 1
    raw.usage_metadata["total_tokens"] = 9
    with pytest.raises(ValidationError):
        ipc.groq_frame(raw)
    raw.usage_metadata = {}
    with pytest.raises(Refused):
        ipc.groq_frame(raw)
    raw.tool_calls = ["unexpected"]
    with pytest.raises(Refused):
        ipc.groq_frame(raw)


def test_revocation_and_projection(tmp_path, objective, monkeypatch):
    b, case, path, c, p = objective
    book = Ledger.provision(tmp_path / "private", b)
    with pytest.raises(Refused):
        asyncio.run(plan_for(path, c, case, "C-controlled", book, p, lambda: "revoked"))
    assert book.audit()["attempts"] == 0
    with pytest.raises(ValueError):
        asyncio.run(
            plan_for(
                path, c, case, "C-controlled", book, p.model_copy(update={"model": "changed"}), lambda: p.pin
            )
        )
    with pytest.raises(Refused):
        asyncio.run(plan_for(path, c, case, "C-live", book, p, lambda: p.pin))
    with pytest.raises(Refused):
        consent(c.model_copy(update={"entries": c.entries[::-1]}), case, b)
    raw = json.loads(message(case, c))
    raw["alternatives"][1]["id"] = raw["alternatives"][0]["id"]
    for invalid in (raw, dict(raw, extra="leak")):
        with pytest.raises(Refused):
            ipc.packet(json.dumps(invalid))
    with pytest.raises(Refused):
        ipc.packet("x" * 4097)
    original = ipc.exchange
    approvals = [p.pin]

    async def revoke(*args):
        result = await original(*args)
        approvals.clear()
        return result

    monkeypatch.setattr(ipc, "exchange", revoke)
    plan, events = asyncio.run(
        plan_for(path, c, case, "C-controlled", book, p, lambda: approvals[0] if approvals else "")
    )
    assert not plan.proposal and len(events) == book.audit()["uncertain"] == 1


def test_late_response_and_cleanup(objective, monkeypatch):
    _, case, _, c, _ = objective
    original = asyncio.create_subprocess_exec
    children = []

    async def capture(*args, **kwargs):
        assert set(kwargs["env"]) <= {"SystemRoot", "SYSTEMROOT"}
        assert kwargs["close_fds"] and "-I" in args and "-S" in args
        child = await original(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)

    async def run():
        transport = ipc.Transport("slow", time.perf_counter() + 0.6, lambda: True)
        with pytest.raises(TimeoutError):
            await transport(message(case, c))
        assert transport.events[0].outcome == "timeout"

    asyncio.run(run())
    assert len(children) == 1 and children[0].returncode is not None


def test_frame_limits_and_control_responses(objective):
    _, case, _, c, _ = objective
    data = ipc.packet(message(case, c))
    for mode in ("repair", "missing", "first", "clarify", "abstain", "stale", "outage", "quota"):
        reply = ipc.Frame.model_validate_json(respond(data, mode))
        assert (reply.usage is None) == (mode == "missing")
    assert len(respond(data, "large")) > 4096
    wire = json.loads(data)
    for raw in (
        b"x" * 6145,
        json.dumps(wire | dict(model="other")).encode(),
        json.dumps(wire | dict(message=wire["message"] | dict(extra="x"))).encode(),
        json.dumps(wire | dict(message=wire["message"] | dict(schema_correction=1))).encode(),
    ):
        with pytest.raises(ValueError):
            respond(raw, "first")
    with pytest.raises(ValueError):
        respond(data, "crash")


def test_process_cancel_during_start(objective, monkeypatch):
    _, case, _, c, _ = objective
    children = []
    create = asyncio.create_subprocess_exec

    async def run():
        started = asyncio.Event()

        async def delayed(*args, **kw):
            child = await create(*args, **kw)
            children.append(child)
            started.set()
            await asyncio.sleep(0.05)
            return child

        monkeypatch.setattr(asyncio, "create_subprocess_exec", delayed)
        task = asyncio.create_task(
            ipc.exchange(ipc.packet(message(case, c)), "slow", time.perf_counter() + 3, lambda: True)
        )
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert children[0].returncode is not None
