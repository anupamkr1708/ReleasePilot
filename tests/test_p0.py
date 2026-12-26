"""P0 acceptance. Observe persisted state independently of engine counters."""

import asyncio
import json
import multiprocessing
import sqlite3
import time
from contextlib import closing

import httpx
import pytest

from releasepilot.engine.errors import ConfigError, Refused
from releasepilot.engine.service import Service
from releasepilot.engine.spec import load
from releasepilot.engine.store import DDL, Store
from targets.harness import target

from .engine_support import run, service
from .fake_browser import FakeBrowser, FakeSession

WIDGETS = "reserve-widgets"


def balances(t):
    inventory = t.name == "inventory"
    path = t.workspace / ("state.sqlite" if inventory else "events.sqlite")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if inventory:
            return [
                *db.execute("SELECT COUNT(*),COALESCE(SUM(units),0) FROM reservations").fetchone(),
                db.execute("SELECT available FROM stock WHERE sku='WID-001'").fetchone()[0],
            ]
        return [
            json.loads(row[0])["monthly_cents"] for row in db.execute("SELECT body FROM events ORDER BY seq")
        ]


def check_original(s, t, initial):
    rid = initial["run_id"]
    expected = [1, 6, 34] if t.name == "inventory" else [3900]
    assert balances(t) == expected
    assert t.boundary.attempts == t.boundary.accepted == 1
    for index in range(10):
        doc = run(s.reverify(rid))
        assert len(doc["verifications"]) == index + 2
        assert doc["historical_verdict"] == doc["verdict"] == "functional_regression"
        assert doc["recovery"] == "failed" and doc["dispatch_outcome"] == "confirmed_committed"
        proof = doc["original_verification"]
        assert proof["committed"] and proof["business"] == "incorrect"
        assert proof["correlation_id"] == initial["correlation_id"]
        assert proof["operation_id"] == initial["operation_id"]
        assert balances(t) == expected and t.boundary.attempts == 1


@pytest.mark.parametrize(("app", "scenario"), [("inventory", WIDGETS), ("billing", "team-plan")])
def test_history_survives_repair_and_fresh_trial(tmp_path, app, scenario):
    with target(app, tmp_path, defect=True) as t:
        s, b = service(tmp_path, t, app)
        assert balances(t) == ([0, 0, 40] if app == "inventory" else [])
        r = run(t.verify(s, scenario))
        s.approve(r["run_id"], r["proposal"]["digest"], "operator")
        run(s.execute(r["run_id"]))
        check_original(s, t, r)
        assert len(b.sessions) == 1
        with target(app, tmp_path / "future") as fresh:
            fresh.require_isolation(t)
            future, _ = service(tmp_path / "future", fresh, app)
            assert balances(fresh) == ([0, 0, 40] if app == "inventory" else [])
            other = run(fresh.verify(future, scenario))
            assert other["verdict"] == "pass"
            assert balances(fresh) == ([1, 3, 37] if app == "inventory" else [4900])
            for k in ("run_id", "operation_id", "correlation_id"):
                assert r[k] != other[k]
            assert future.reconcile_business(other["run_id"])["original_verification"]["verdict"] == "pass"
            assert s.report(r["run_id"])["recovery"] == "failed"
            assert (
                s.store.business(r["run_id"])["permission_id"]
                != future.store.business(other["run_id"])["permission_id"]
            )


def test_wrong_key_and_nonunique_business_reference(tmp_path):
    with target("billing", tmp_path) as t:
        s, _ = service(tmp_path, t, "billing")
        r = run(t.verify(s, "team-plan"))

        def observe():
            return s.reconcile_business(r["run_id"])["original_verification"]

        with closing(sqlite3.connect(t.workspace / "events.sqlite")) as db:
            db.execute("UPDATE events SET body=json_set(body,'$.po_reference','another')")
            db.commit()
            assert observe()["reason_code"] == "identity_mismatch"
            db.execute("INSERT INTO events(po_reference,body) SELECT po_reference,body FROM events")
            db.commit()
            assert observe()["reason_code"] == "ambiguous_identity"
        assert t.boundary.attempts == 1


def test_delayed_record_and_unrelated_activity(tmp_path):
    with target("inventory", tmp_path) as t:
        s, _ = service(tmp_path, t, "inventory")
        r = run(t.verify(s, WIDGETS))

        def observe():
            return s.reconcile_business(r["run_id"])["original_verification"]

        with closing(sqlite3.connect(t.workspace / "state.sqlite")) as db:
            db.execute("UPDATE stock SET available=1")
            db.commit()
            assert observe()["verdict"] == "pass"
            db.execute("UPDATE reservations SET sku='GAD-002'")
            db.commit()
            assert observe()["reason_code"] == "identity_mismatch"
            db.execute("UPDATE reservations SET reference='other',sku='WID-001'")
            db.commit()
            assert observe()["reason_code"] == "not_visible"
            db.execute("UPDATE reservations SET reference=?", (r["correlation_id"],))
            db.commit()
            assert observe()["verdict"] == "pass"
        assert s.store.business(r["run_id"])["baseline"]["preconditions"][0]["actual"] == 40
        assert t.boundary.attempts == 1


@pytest.mark.parametrize(
    "change",
    [
        "absent",
        "expired",
        "wrong_scenario",
        "payload",
        "omitted",
        "destructive_test_write",
        "remediation_write",
        "late",
        "multiple",
        "production",
        "wrong_instance",
        "harmless",
        "untrusted_read",
        "staging",
    ],
)
def test_denied_before_browser(tmp_path, change):
    with target("inventory", tmp_path, staging=change == "staging") as t:
        s, b = service(tmp_path, t, "inventory")
        grant = t.authorize(s.store.directory, WIDGETS, ttl=0.1 if change == "expired" else 60)
        path = t.profile.parent / "scenarios/reserve-widgets.json"
        doc = json.loads(path.read_text())
        last = doc["steps"][-1]
        if change in {"absent", "staging"}:
            grant = ""
        elif change == "expired":
            time.sleep(0.2)
        elif change == "payload":
            doc["mutation"]["payload"]["units"] = 4
        elif change == "omitted":
            last.pop("effect")
        elif change == "multiple":
            doc["steps"].append(last)
        elif change == "late":
            doc["steps"].append(
                {
                    "effect": "read_only",
                    "action": "fill",
                    "value": "{input.undeclared}",
                    "target": {"role": "textbox", "name": "Name"},
                }
            )
        elif change == "harmless":
            last["target"]["name"] = "Continue"
        elif change in ("production", "wrong_instance"):
            profile = json.loads(t.profile.read_text())
            profile["target"]["environment" if change == "production" else "instance"] = "production"
            t.profile.write_text(json.dumps(profile))
        elif change == "untrusted_read":
            last["effect"] = "read_only"
        elif change.endswith("_write"):
            last["effect"] = change
        path.write_text(json.dumps(doc, indent=2) + "\n")
        with pytest.raises((ConfigError, Refused)):
            run(
                s.verify(
                    t.profile, "reserve-gadgets" if change == "wrong_scenario" else WIDGETS, grant_id=grant
                )
            )
        assert not b.sessions and t.boundary.attempts == 0 and balances(t) == [0, 0, 40]


def test_enforced_staging_and_grant_separation(tmp_path):
    with target("inventory", tmp_path, staging=True, defect=True) as t:
        s, b = service(tmp_path, t, "inventory")
        grant = t.authorize(s.store.directory, WIDGETS)
        response = httpx.post(
            f"http://127.0.0.1:{t.port}/api/reservations",
            json={"units": 3, "sku": "WID-001", "reference": "not_an_authorized_key"},
            trust_env=False,
        )
        assert response.status_code == 403 and balances(t) == [0, 0, 40]
        r = run(s.verify(t.profile, WIDGETS, grant_id=grant))
        assert t.boundary.accepted == 1 and r["verdict"] == "functional_regression"
        for wrong in (grant, r["proposal"]["digest"], r["proposal"]["approval_id"]):
            with pytest.raises(Refused, match="grant_required"):
                run(s.verify(t.profile, WIDGETS, grant_id=wrong))
        with pytest.raises(Refused, match="digest_mismatch"):
            s.approve(r["run_id"], grant, "operator")
        assert len(b.sessions) == 1 and balances(t) == [1, 6, 34]


def test_transactional_migration_and_legacy_read_only(tmp_path, monkeypatch):
    import releasepilot.engine.store as module

    with closing(sqlite3.connect(tmp_path / "engine.sqlite")) as db:
        db.executescript(DDL + "PRAGMA user_version=1;")
        db.execute("INSERT INTO runs VALUES ('r','t','s','old',0,'{}')")
        db.commit()
        with monkeypatch.context() as patch:
            patch.setattr(module, "JOURNAL", module.JOURNAL + "INVALID;")
            with pytest.raises(sqlite3.OperationalError):
                Store(tmp_path)
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='permissions'").fetchall()
        store = Store(tmp_path)
        assert store.run("r")["record"] == {} and store.business("r") is None
        assert store.pending() == [] and db.execute("PRAGMA foreign_key_check").fetchall() == []


def _worker(state, path, environ, grant, phase, pipe):
    """Child stops on a two-way barrier. Parent terminates without Python cleanup."""

    def stop():
        pipe.send("blocked")
        pipe.recv()

    s = Service(state, environ=environ, browser=FakeBrowser("inventory"))
    with pytest.MonkeyPatch.context() as patch:

        def intercept(owner, method, after=False):
            original = getattr(owner, method)

            def wrapper(*args, **kwargs):
                if not after:
                    stop()
                result = original(*args, **kwargs)
                if after:
                    stop()
                return result

            patch.setattr(owner, method, wrapper)

        if phase in {"before_intent", "intent"}:
            intercept(s.store, "dispatch", phase == "intent")
        elif phase in {"dispatch", "committed"}:
            original_post = FakeSession._post

            async def send(self, *args):
                if phase == "dispatch":
                    stop()
                response = await original_post(self, *args)
                stop()
                return response

            patch.setattr(FakeSession, "_post", send)
        elif phase in {"receipt", "reconciliation"}:
            original_event = s.store._event

            def event(db, rid, new, reason):
                original_event(db, rid, new, reason)
                if new == "confirmed_committed":
                    stop()

            patch.setattr(s.store, "_event", event)
        elif phase == "proposal":
            intercept(s, "_propose")
        if phase == "reconciliation":
            s.reconcile_business(grant)
        else:
            run(s.verify(path, WIDGETS, grant_id=grant))


def _reopen(state, environ, rid, pipe):
    s = Service(state, environ=environ)
    doc = s.reconcile_business(rid)
    pipe.send((doc["dispatch_outcome"], doc["original_verification"], doc["historical_verdict"]))


@pytest.mark.parametrize(
    ("phase", "state", "count"),
    [
        ("before_intent", "confirmed_not_executed", 0),
        ("intent", "unknown", 0),
        ("dispatch", "unknown", 0),
        ("committed", "confirmed_committed", 1),
        ("receipt", "confirmed_committed", 1),
        ("proposal", "confirmed_committed", 1),
        ("reconciliation", "confirmed_committed", 1),
    ],
)
def test_process_loss(tmp_path, phase, state, count):
    ctx = multiprocessing.get_context("spawn")
    with target("inventory", tmp_path) as t:
        s, _ = service(tmp_path, t, "inventory")
        directory = s.store.directory
        grant = t.authorize(directory, WIDGETS)
        argument = grant
        if phase == "reconciliation":
            argument = run(s.verify(t.profile, WIDGETS, grant_id=grant))["run_id"]
        parent, child = ctx.Pipe()
        worker = ctx.Process(target=_worker, args=(directory, t.profile, t.environ, argument, phase, child))
        worker.start()
        try:
            assert parent.poll(40) and parent.recv() == "blocked"
            with closing(sqlite3.connect(s.store.path)) as db:
                rid, prior = db.execute("SELECT run_id,state FROM business").fetchone()
            if phase == "receipt":
                assert prior == "dispatch_intent"
            with pytest.raises(Refused, match="run_busy"):
                s.reconcile_business(rid)
        finally:
            worker.kill()
            worker.join(10)
        assert not worker.is_alive()
        second = ctx.Process(target=_reopen, args=(directory, t.environ, rid, child))
        second.start()
        second.join(35)
        if second.is_alive():
            second.kill()
            second.join(5)
        assert second.exitcode == 0 and parent.poll(1)
        outcome, proof, initial = parent.recv()
        assert outcome == state
        if phase in {"committed", "receipt"}:
            assert proof["business"] == "correct" and initial == proof["verdict"] == "inconclusive"
        assert s.reconcile_business(rid)["dispatch_outcome"] == state
        with pytest.raises(Refused, match="grant_required"):
            run(s.verify(t.profile, WIDGETS, grant_id=grant))
        assert t.boundary.attempts == balances(t)[0] == count


@pytest.mark.parametrize("after", [False, True])
def test_cancellation_propagates_and_is_observed(tmp_path, monkeypatch, after):
    with target("inventory", tmp_path) as t:
        s, _ = service(tmp_path, t, "inventory")
        original = FakeSession.click

        async def cancel(self, ref):
            if after:
                await original(self, ref)
            raise asyncio.CancelledError

        monkeypatch.setattr(FakeSession, "click", cancel)
        with pytest.raises(asyncio.CancelledError):
            run(t.verify(s, WIDGETS))
        reopened = Service(s.store.directory, environ=t.environ)
        (rid,) = reopened.unfinished
        assert reopened.reconcile_business(rid)["dispatch_outcome"] == (
            "confirmed_committed" if after else "unknown"
        )
        assert t.boundary.attempts == int(after)


def test_one_winner_many_observers(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    with target("inventory", tmp_path) as t:
        s, _ = service(tmp_path, t, "inventory")
        grant = t.authorize(s.store.directory, WIDGETS)

        def dispatch(_):
            try:
                return run(s.verify(t.profile, WIDGETS, grant_id=grant))["run_id"]
            except Refused as exc:
                assert exc.code == "grant_required"
                return None

        with ThreadPoolExecutor(2) as pool:
            (rid,) = [r for r in pool.map(dispatch, range(2)) if r]
            observations = list(pool.map(s.reconcile_business, [rid] * 4))
        assert all(d["original_verification"]["verdict"] == "pass" for d in observations)
        assert len(s.store.verifications(rid)) == 4 and t.boundary.accepted == 1


def test_grant_expires_waiting_for_dispatch_lock(tmp_path, monkeypatch):
    import threading

    with target("inventory", tmp_path) as t:
        s, _ = service(tmp_path, t, "inventory")
        real = s.store.dispatch

        def contend(rid, grant, baseline, validate):
            with closing(sqlite3.connect(s.store.path, check_same_thread=False)) as lock:
                lock.execute("BEGIN IMMEDIATE")
                timer = threading.Timer(0.25, lock.rollback)
                timer.start()
                try:
                    with monkeypatch.context() as patch:
                        clock = time.monotonic()
                        patch.setattr(time, "time", lambda: grant.expires - 0.15 + time.monotonic() - clock)
                        real(rid, grant, baseline, validate)
                finally:
                    timer.join()

        monkeypatch.setattr(s.store, "dispatch", contend)
        r = run(t.verify(s, WIDGETS))
        assert r["dispatch_outcome"] == "confirmed_not_executed" and t.boundary.attempts == 0
        assert any(e.get("detail") == "grant_expired" for e in r["timeline"])


def test_observation_only_production_contract_has_no_browser_or_http(tmp_path):
    from releasepilot.engine.permissions import Grant

    with target("inventory", tmp_path) as t:
        path = t.profile.parent / "scenarios/reserve-widgets.json"
        doc = json.loads(path.read_text())
        doc.update(
            steps=[],
            responses=[],
            ui_fields={},
            preconditions=[],
            assertions=[
                {
                    "id": "balance",
                    "evidence": "stock",
                    "pointer": "/available",
                    "op": "equals",
                    "expected": 40,
                }
            ],
        )
        doc.pop("mutation")
        path.write_text(json.dumps(doc))
        profile = json.loads(t.profile.read_text())
        profile["target"].update(environment="production", allowed_effects=["read_only"])
        profile.pop("health")
        profile.update(
            remediations=[],
            scenario_contracts=profile["scenario_contracts"][:1],
            evidence_sources=[
                {
                    "adapter": "sqlite",
                    "id": "stock",
                    "database": "state.sqlite",
                    "table": "stock",
                    "key_column": "sku",
                    "key": "{input.sku}",
                    "columns": ["available"],
                }
            ],
        )
        t.profile.write_text(json.dumps(profile))
        loaded = load(t.profile)
        s, b = service(tmp_path, t, "inventory")
        grant = Grant.issue(loaded, loaded.scenario(WIDGETS), t.environ, 60)
        s.store.issue(grant)
        report = run(s.verify(t.profile, WIDGETS, grant_id=grant.grant_id))
        assert report["verdict"] == "pass" and not b.sessions and not t.boundary.attempts
        assert report["dispatch_outcome"] == "confirmed_not_executed"


def test_lost_receipt_cannot_cross_storage_or_contract(tmp_path):
    with target("inventory", tmp_path) as original, target("inventory", tmp_path / "other") as other:
        s, _ = service(tmp_path, original, "inventory")
        grant = original.authorize(s.store.directory, WIDGETS)
        other_service = Service(s.store.directory, browser=FakeBrowser("inventory"), environ=other.environ)
        with pytest.raises(Refused, match="binding_changed"):
            run(other_service.verify(original.profile, WIDGETS, grant_id=grant))
        r = run(s.verify(original.profile, WIDGETS, grant_id=grant))
        assert (
            other_service.reconcile_business(r["run_id"])["original_verification"]["reason_code"]
            == "binding_changed"
        )
        with pytest.raises(Refused, match="shared_storage"):
            original.require_isolation(original)
        other.require_isolation(original)
        assert other.boundary.attempts == 0


def test_failed_intent_transaction_sends_nothing(tmp_path, monkeypatch):
    with target("inventory", tmp_path) as t:
        s, _ = service(tmp_path, t, "inventory")
        save = s.store._event

        def interrupt(db, rid, state, reason):
            save(db, rid, state, reason)
            if state == "dispatch_intent":
                raise sqlite3.OperationalError("cannot commit intent")

        monkeypatch.setattr(s.store, "_event", interrupt)
        r = run(t.verify(s, WIDGETS))
        assert r["dispatch_outcome"] == "confirmed_not_executed"
        assert s.store.business(r["run_id"])["spent"] is None
        assert t.boundary.attempts == 0 and balances(t) == [0, 0, 40]


def test_compiler_refuses_invalid_secondary_before_browser(tmp_path):
    with target("inventory", tmp_path) as t:
        s, b = service(tmp_path, t, "inventory")
        grant = t.authorize(s.store.directory, WIDGETS)
        path = t.profile.parent / "scenarios/reserve-widgets.json"
        doc = json.loads(path.read_text())
        doc["assertions"][-1]["expected_from"] = {"evidence": "ui", "pointer": "/missing"}
        path.write_text(json.dumps(doc))
        with pytest.raises(ConfigError, match="unknown_ui_field"):
            run(s.verify(t.profile, WIDGETS, grant_id=grant))
        assert b.sessions == [] and t.boundary.attempts == 0


def test_manifest_rejects_missing_extra_duplicate_and_skipped():
    from scripts.evaluate_p0 import summarize

    manifest = {"case": ("inventory", WIDGETS, "pass", [])}
    row = {"case": "case", "repeat": 0, "expected": "pass", "actual": "pass", "phases": [{}]}
    for invalid in (
        [],
        [row, row],
        [dict(row, case="unknown")],
        [dict(row, phases=[])],
        [dict(row, actual="skipped")],
    ):
        with pytest.raises(ValueError):
            summarize(invalid, manifest, 1)
