"""Controlled synthetic checks only. No live third-party service, grants or credentials."""

import asyncio
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from releasepilot.engine import evidence, journey
from releasepilot.engine.assertions import evaluate
from releasepilot.engine.budget import command
from releasepilot.engine.errors import ConfigError, Refused
from releasepilot.engine.evidence import Context, RestReadOnly, SqliteReadOnly
from releasepilot.engine.journey import Journey
from releasepilot.engine.netpolicy import Origin, Pinned
from releasepilot.engine.permissions import Grant
from releasepilot.engine.service import Service
from releasepilot.engine.spec import Assertion, Health, RestSource, Visibility, load
from releasepilot.engine.store import Store

from .engine_support import run, service, target

BOUNDARY = {"version": "1", "instance": "fixture", "rest": "instance_header", "exchange": "fixture_receipt"}
MARKER = {"status": 202, "pointer": "/phase", "equals": "queued"}
PIN = Pinned(Origin("http", "127.0.0.1", 8811), "127.0.0.1")


def context(**kw):
    return Context(
        "run",
        "demo",
        "send",
        "trace",
        {"correlation_id": "trace", "input.code": "entry"},
        PIN,
        None,
        4096,
        2,
        instance="itest",
        payload={"code": "entry", "token": "trace"},
        **kw,
    )


def source(**visibility):
    return RestSource.model_validate(
        dict(
            id="reading",
            adapter="rest",
            path="/records/{input.code}",
            identity={"/token": "payload.token", "/code": "payload.code"},
            fields={"/token": "string", "/code": "string"},
            absent=dict(status=404, pointer="/record", equals="missing"),
            visibility=dict({"reads": 2, "seconds": 1.0, "delay": 0.01}, **visibility),
        )
    )


@pytest.mark.parametrize(
    ("status", "body", "detail"),
    [
        (202, b"{}", "pending_marker_mismatch"),
        (202, b'{"phase":true}', "pending_marker_mismatch"),
        (202, b'{"phase":"another"}', "pending_marker_mismatch"),
        (202, b'{"phase":"queued","phase":"queued"}', "invalid_json"),
        (202, b'{"phase":NaN}', "invalid_json"),
        (202, b"broken", "invalid_json"),
        (503, b'{"phase":"queued"}', "unexpected_status"),
        (404, b'{"other":"missing"}', "unexpected_status"),
        (403, b"{}", "authentication_failed"),
        (200, b'{"code":"entry","token":"other"}', "identity_mismatch"),
    ],
)
def test_terminal_observations(monkeypatch, status, body, detail):
    fetch = AsyncMock(return_value=(status, body))
    monkeypatch.setattr(evidence, "fetch", fetch)
    item = run(RestReadOnly().collect("x", source(pending_when=[MARKER]), context()))
    assert (item.status, item.detail, fetch.await_count) == ("unavailable", detail, 1)


@pytest.mark.parametrize(
    ("expected", "value", "reads"),
    [(True, 1, 1), (1, True, 1), (1, 1.0, 1), (1, 1, 2), ("queued", "queued", 2)],
)
def test_marker_types(monkeypatch, expected, value, reads):
    fetch = AsyncMock(
        side_effect=[(202, json.dumps({"phase": value}).encode()), (200, b'{"code":"entry","token":"trace"}')]
    )
    monkeypatch.setattr(evidence, "fetch", fetch)
    item = run(RestReadOnly().collect("x", source(pending_when=[dict(MARKER, equals=expected)]), context()))
    assert fetch.await_count == reads and (item.status == "observed") == (reads == 2)


def test_status_only_stays_status_only(monkeypatch):
    fetch = AsyncMock(return_value=(202, b"not-json"))
    monkeypatch.setattr(evidence, "fetch", fetch)
    item = run(RestReadOnly().collect("x", source(pending=[202]), context()))
    assert fetch.await_count == 2 and item.detail == "visibility_pending"


@pytest.mark.parametrize(
    "values",
    [
        dict(pending=[202], pending_when=[MARKER]),
        dict(pending_when=[MARKER, MARKER]),
        dict(pending_when=[dict(MARKER, pointer="/x~3")]),
        dict(pending_when=[dict(MARKER, equals=None)]),
        dict(anchor="response_arrival"),
        dict(pending_when=[dict(MARKER, status=200)]),
    ],
)
def test_invalid_visibility(values):
    with pytest.raises(ValidationError):
        Visibility.model_validate(values)


@pytest.mark.parametrize(
    ("anchor", "elapsed", "detail", "calls"),
    [
        (None, 0, "anchor_unavailable", 0),
        (12, 0, "anchor_unavailable", 0),
        (9, 0, "visibility_deadline", 0),
        (9.5, 0.5, "visibility_deadline", 1),
        (9.5, 0.51, "visibility_deadline", 1),
        (9.5, 0.49, None, 1),
    ],
)
def test_anchor_and_late_response(monkeypatch, anchor, elapsed, detail, calls):
    clock = SimpleNamespace(t=10.0)
    monkeypatch.setattr(evidence, "time", SimpleNamespace(monotonic=lambda: clock.t))

    async def answer(*args, **kwargs):
        clock.t += elapsed
        return 200, b'{"code":"entry","token":"trace"}'

    fetch = AsyncMock(side_effect=answer)
    monkeypatch.setattr(evidence, "fetch", fetch)
    item = run(
        RestReadOnly().collect(
            "x", source(anchor="dispatch_lower_bound"), context(dispatch_lower_bound=anchor)
        )
    )
    assert item.detail == detail and fetch.await_count == calls


def test_no_poll_without_time_for_delay(monkeypatch):
    fetch = AsyncMock(return_value=(202, b'{"phase":"queued"}'))
    monkeypatch.setattr(evidence, "fetch", fetch)
    item = run(RestReadOnly().collect("x", source(delay=1.0, pending_when=[MARKER]), context()))
    assert item.detail == "visibility_pending" and fetch.await_count == 1


def test_command_clips_stream(monkeypatch):
    async def stall(*args, **kwargs):
        await asyncio.Event().wait()

    fetch = AsyncMock(side_effect=stall)
    monkeypatch.setattr(evidence, "fetch", fetch)

    async def scenario():
        with command(0.08):
            return await RestReadOnly().collect("x", source(seconds=10.0), context())

    assert run(scenario()).detail == "visibility_deadline" and fetch.await_count == 1


def test_cancel_during_delay(monkeypatch):
    sent = asyncio.Event()

    async def answer(*args, **kwargs):
        sent.set()
        return 202, b'{"phase":"queued"}'

    fetch = AsyncMock(side_effect=answer)
    monkeypatch.setattr(evidence, "fetch", fetch)

    async def scenario():
        t = asyncio.create_task(
            RestReadOnly().collect("x", source(seconds=5.0, delay=1.0, pending_when=[MARKER]), context())
        )
        await asyncio.wait_for(sent.wait(), 1)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t

    run(scenario())
    assert fetch.await_count == 1


def health_subject(seconds):
    health = Health(path="/live", pointer="/open", equals=True, seconds=seconds)
    return SimpleNamespace(
        scenario=SimpleNamespace(mutation=True),
        grant=SimpleNamespace(instance="itest"),
        trace=journey.Trace(),
        pins=[PIN],
        target=SimpleNamespace(profile=SimpleNamespace(health=health)),
    )


@pytest.mark.parametrize(
    ("duration", "result"), [(1.99, None), (2.0, "health_check_failed"), (2.01, "health_check_failed")]
)
def test_health_elapsed(monkeypatch, duration, result):
    clock = SimpleNamespace(t=0.0)
    monkeypatch.setattr(journey, "time", SimpleNamespace(monotonic=lambda: clock.t))

    async def answer(pin, path, headers, limit, timeout):
        if path == "/live":
            assert timeout == 2
            clock.t += duration
            return 200, b'{"open":true}'
        return 200, b'{"instance":"test"}'

    monkeypatch.setattr(evidence, "fetch", answer)
    assert run(Journey.healthy(health_subject(2))) == result


def test_health_stalled_body_and_cancel(monkeypatch):
    async def answer(pin, path, *args):
        if path == "/live":
            await asyncio.Event().wait()
        return 200, b'{"instance":"test"}'

    monkeypatch.setattr(evidence, "fetch", answer)
    assert run(Journey.healthy(health_subject(0.05))) == "target_unreachable"

    async def cancel():
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(Journey.healthy(health_subject(5)), 0.05)

    run(cancel())


@pytest.mark.parametrize(
    ("status", "body", "result"),
    [
        (404, b'{"record":"missing"}', "passed"),
        (404, b"{}", "indeterminate"),
        (404, b"not-json", "indeterminate"),
        (200, b'{"code":"entry","token":"trace"}', "failed"),
    ],
)
def test_exact_absence(monkeypatch, status, body, result):
    monkeypatch.setattr(evidence, "fetch", AsyncMock(return_value=(status, body)))
    a = Assertion(id="new", op="absent", evidence="before:reading")
    item = run(RestReadOnly().collect(a.evidence, source(), context()))
    assert evaluate(a, {a.evidence: item}, "trace").result == result
    untrusted = item.model_copy(update={"status": "absent", "detail": "empty_collection"})
    assert evaluate(a, {a.evidence: untrusted}, "trace").result == "indeterminate"


def example(root, domain):
    """Two unrelated test contracts use different status predicates and paths."""
    if domain == "library":
        route, code, marker = "/accessions", "vol7", MARKER
    else:
        route, code, marker = "/parcels", "box8", dict(status=425, pointer="/sorting", equals=True)
    profile = dict(
        schema_version="3",
        write_boundary=BOUNDARY,
        target=dict(
            id=domain,
            instance="itest",
            name=domain,
            environment="local",
            allowed_effects=["read_only", "test_write"],
        ),
        connection=dict(base_url="http://127.0.0.1:8811", allowed_origins=["http://127.0.0.1:8811"]),
        workspace_env="DESK",
        health=dict(path="/live", pointer="/open", equals=True, seconds=2.0),
        evidence_sources=[
            dict(
                adapter="sqlite",
                id="entry",
                database="items.sqlite",
                table="items",
                key_column="token",
                key="{correlation_id}",
                columns=["token", "code", "units"],
                fields={"/token": "string", "/code": "string", "/units": "integer"},
                identity={"/token": "key", "/code": "payload.code", "/units": "payload.units"},
            ),
            source(pending_when=[marker], anchor="dispatch_lower_bound").model_dump(),
        ],
        scenario_contracts=[dict(id="send", file="send.json")],
    )
    ident = dict(code="{input.code}", units=1)
    scenario = dict(
        schema_version="3",
        id="send",
        objective="Record one " + domain + " entry",
        version="1",
        inputs={"code": code},
        entry="/",
        navigation_effect="read_only",
        correlation=dict(query_param="token"),
        preconditions=[dict(id="unused", evidence="before:entry", op="absent")],
        steps=[
            dict(
                action="fill",
                target=dict(role="textbox", name="Code"),
                value="{input.code}",
                effect="read_only",
            ),
            dict(action="click", target=dict(role="button", name="Record"), effect="test_write"),
        ],
        mutation=dict(
            path=route,
            payload=dict(ident, token="{correlation_id}"),
            identity_fields={"code": "code", "units": "units"},
            proof=dict(
                database="items.sqlite", table="items", key="token", identity=ident, invariants=dict(done=1)
            ),
        ),
        responses=[dict(id="post", method="POST", path=route)],
        assertions=[
            dict(id="status", evidence="response:post", op="equals", pointer="/status", expected=201),
            dict(id="count", evidence="response:post", op="equals", pointer="/count", expected=1),
            dict(id="units", evidence="entry", op="equals", pointer="/units", expected=1),
            dict(
                id="linked",
                evidence="reading",
                op="equals",
                pointer="/token",
                expected_from={"run": "correlation_id"},
            ),
        ],
    )
    file = root / "profile.json"
    file.write_text(json.dumps(profile))
    (root / "send.json").write_text(json.dumps(scenario))
    return file


@pytest.mark.parametrize("domain", ["library", "parcel"])
def test_disposable_contract(tmp_path, domain, monkeypatch):
    path = example(tmp_path, domain)
    reviewed = load(path)
    sc = reviewed.scenario("send")
    db = tmp_path / "items.sqlite"
    with closing(sqlite3.connect(db)) as con:
        con.execute("CREATE TABLE items(token TEXT PRIMARY KEY,code TEXT,units INTEGER,done INTEGER)")
    env = {"DESK": str(tmp_path)}
    grant = Grant.issue(reviewed, sc, env, 60)
    ctx = replace(
        context(dispatch_lower_bound=evidence.time.monotonic()),
        workspace=tmp_path,
        values={"correlation_id": grant.key, "input.code": sc.inputs["code"]},
        payload={"code": sc.inputs["code"], "token": grant.key, "units": 1},
    )
    sql, api = reviewed.profile.evidence_sources
    a = sc.preconditions[0]

    def absence():
        before = run(SqliteReadOnly().collect(a.evidence, sql, ctx))
        return evaluate(a, {a.evidence: before}, grant.key).result

    assert absence() == "passed"
    with closing(sqlite3.connect(db)) as con:
        con.execute("INSERT INTO items VALUES(?,?,1,1)", (grant.key, sc.inputs["code"]))
        con.commit()
    assert absence() == "failed"
    predicate = api.visibility.pending_when[0]
    pending = {predicate.pointer[1:]: predicate.equals}
    fetch = AsyncMock(
        side_effect=[
            (predicate.status, json.dumps(pending).encode()),
            (200, json.dumps(ctx.payload).encode()),
        ]
    )
    monkeypatch.setattr(evidence, "fetch", fetch)
    item = run(RestReadOnly().collect(api.id, api, ctx))
    assert item.status == "observed" and fetch.await_count == 2
    db.rename(tmp_path / "prior.sqlite")
    db.touch()
    with pytest.raises(Refused, match="binding_changed"):
        grant.validate_binding(reviewed, sc, env)
    assert absence() == "indeterminate"


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("instance", "operator_lifecycle", "unsupported_instance_proof"),
        ("rest", "operator_lifecycle", "unsupported_rest_proof"),
        ("exchange", "typed_http", "unsupported_exchange_proof"),
        ("version", "2", "invalid_profile"),
    ],
)
def test_refuse_before_grant_or_probe(tmp_path, monkeypatch, field, value, reason):
    path = example(tmp_path, "library")
    doc = json.loads(path.read_text())
    doc["write_boundary"][field] = value
    path.write_text(json.dumps(doc))
    fetch = AsyncMock()
    browser = SimpleNamespace(open=AsyncMock())
    monkeypatch.setattr(evidence, "fetch", fetch)
    engine = Service(tmp_path / "private", browser=browser)
    with pytest.raises(ConfigError, match=reason):
        run(engine.verify(path, "send"))
    fetch.assert_not_called()
    browser.open.assert_not_called()
    assert not engine.store.pending()


def test_compiler_limits_absence(tmp_path):
    path = example(tmp_path, "parcel")
    f = tmp_path / "send.json"
    sc = json.loads(f.read_text())
    sc["preconditions"][0]["evidence"] = "before:reading"
    f.write_text(json.dumps(sc))
    with pytest.raises(ConfigError, match="invalid_anchor"):
        load(path)
    doc = json.loads(path.read_text())
    api = doc["evidence_sources"][1]
    api["visibility"]["anchor"] = "collection"
    path.write_text(json.dumps(doc))
    assert load(path)
    api.pop("absent")
    path.write_text(json.dumps(doc))
    with pytest.raises(ConfigError, match="invalid_absence_check"):
        load(path)
    sc["assertions"].append(sc["preconditions"].pop())
    f.write_text(json.dumps(sc))
    with pytest.raises(ConfigError, match="invalid_absence_check"):
        load(path)


@pytest.mark.parametrize("lost", [True, False])
def test_boundary_and_restart(tmp_path, monkeypatch, lost):
    with target("inventory", tmp_path, fault="delayed") as t:
        doc = json.loads(t.profile.read_text())
        doc["write_boundary"] = BOUNDARY
        doc["health"]["seconds"] = 2.0
        doc["evidence_sources"][0]["visibility"] = dict(
            reads=2,
            seconds=10.0,
            delay=0.01,
            anchor="dispatch_lower_bound",
            pending_when=[dict(status=202, pointer="/pending", equals=True)],
        )
        t.profile.write_text(json.dumps(doc))
        sc = t.profile.parent / "scenarios/reserve-widgets.json"
        contract = json.loads(sc.read_text())
        contract["preconditions"].append(dict(id="unused", op="absent", evidence="before:reservation_db"))
        sc.write_text(json.dumps(contract))
        engine, _ = service(tmp_path, t, "inventory")
        if lost:
            monkeypatch.setattr(Journey, "receipt", AsyncMock(return_value=False))
        review = load(t.profile).sha256
        gid = t.authorize(engine.store.directory, "reserve-widgets", review=review)
        report = run(engine.verify(t.profile, "reserve-widgets", grant_id=gid))
        api = next(item for item in report["evidence"] if item["ref"] == "reservation_api")
        if lost:
            assert report["verdict"] == "inconclusive" and api["detail"] == "anchor_unavailable"
        else:
            assert report["verdict"] == "pass" and api["provenance"]["reads"] == 2
        restarted = Service(engine.store.directory, environ=t.environ)
        again = restarted.reconcile_business(report["run_id"])
        assert again["original_verification"]["writes_dispatched"] == 0
        assert again["historical_verdict"] == report["verdict"]
        with pytest.raises(Refused, match="grant_required"):
            run(restarted.verify(t.profile, "reserve-widgets", grant_id=gid))
        assert t.boundary.attempts == t.boundary.accepted == 1


def test_expiry_overlap_replacement_and_unknown(tmp_path, monkeypatch):
    """Compete for a single synthetic grant without any browser, network or target action."""
    path = example(tmp_path, "library")
    doc = load(path)
    scenario = doc.scenario("send")
    db = tmp_path / "items.sqlite"
    db.touch()
    env = {"DESK": str(tmp_path)}
    store = Store(tmp_path / "state")
    grant = Grant.issue(doc, scenario, env, 60)
    store.issue(grant)
    gate = threading.Barrier(2, timeout=10)

    def bind(reserved):
        reserved.validate_binding(doc, scenario, env)

    def compete(name):
        def together(reserved):
            bind(reserved)
            gate.wait()

        try:
            store.prepare(grant.grant_id, {"run_id": name}, path, together)
        except Refused as error:
            assert error.code == "grant_required"
            return None
        return name

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = [winner for winner in pool.map(compete, ["a", "b"]) if winner]
    assert len(winners) == 1
    winner = winners[0]
    with monkeypatch.context() as scope:
        scope.setattr("releasepilot.engine.permissions.time.time", lambda: grant.expires)
        with pytest.raises(Refused, match="grant_expired"):
            store.dispatch(winner, grant, {}, bind)
    assert store.business(winner)["state"] == "prepared"
    changed = json.loads(path.read_text())
    changed["target"]["instance"] = "ireplacement"
    path.write_text(json.dumps(changed))
    with pytest.raises(Refused, match="binding_changed"):
        grant.validate_binding(load(path), scenario, env)
    # Restore the identical synthetic contract, then simulate a lost acknowledgement.
    assert load(example(tmp_path, "library")).sha256 == doc.sha256
    store.dispatch(winner, grant, {}, bind)
    restarted = Store(tmp_path / "state")
    assert restarted.pending() == [winner]
    with pytest.raises(Refused, match="grant_spent"):
        restarted.dispatch(winner, grant, {}, bind)
    restarted.finish(
        dict(
            run_id=winner,
            verdict="inconclusive",
            writes_dispatched=1,
            write_uncertain=True,
            reason_code="interrupted",
        ),
        False,
    )
    assert restarted.business(winner)["state"] == "unknown"
    assert db.stat().st_size == 0


def test_readiness_instance_fails_before_configured_path(monkeypatch):
    fetch = AsyncMock(return_value=(200, b'{"instance":"different"}'))
    monkeypatch.setattr(evidence, "fetch", fetch)
    assert run(Journey.healthy(health_subject(2))) == "health_check_failed"
    assert fetch.await_count == 1
    assert fetch.await_args.args[1] == "/.well-known/rp-instance"


def test_legacy_health_cap(monkeypatch):
    fetch = AsyncMock(side_effect=[(200, b'{"instance":"test"}'), (200, b'{"open":true}')])
    monkeypatch.setattr(evidence, "fetch", fetch)
    assert run(Journey.healthy(health_subject(None))) is None
    assert fetch.await_args.args[-1] == 3
