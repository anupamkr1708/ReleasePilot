"""R13 ownership tests use only fresh application state."""

import json
import multiprocessing
import sqlite3
import threading
from contextlib import closing
from dataclasses import FrozenInstanceError
from types import SimpleNamespace

import pytest

from releasepilot.engine import report, store
from releasepilot.engine.errors import Refused
from releasepilot.engine.service import ACTION_OUTCOME

from .engine_support import run
from .test_engine_service import approve


@pytest.mark.parametrize("days", [-1, float("nan"), float("inf"), True])
def test_invalid_cutoff_is_refused(tmp_path, days):
    with pytest.raises(Refused, match="invalid_retention"):
        store.Store(tmp_path).purge(days)


def test_partial_publication_and_immutable_snapshot(proposed, monkeypatch):
    s, _, doc = proposed
    rid = doc["run_id"]
    snap = s.store.snapshot(rid)
    folder = s.store.directory / "engine-runs" / rid
    with pytest.raises(FrozenInstanceError):
        snap.operation = None

    def interrupt(path, text):
        if path.name == "summary.md":
            raise OSError
        original(path, text)

    original = report.atomic
    with monkeypatch.context() as patch:
        patch.setattr(report, "atomic", interrupt)
        with pytest.raises(Refused, match="export_incomplete"):
            approve(s, doc)
    with pytest.raises(Refused, match="export_incomplete"):
        report.read_pair(folder)
    assert report.from_snapshot(snap, ACTION_OUTCOME)["approval"]["state"] == "proposed"
    assert s.report(rid)["approval"]["state"] == "approved"
    data, md = report.read_pair(folder)
    assert data["approval"]["state"] == "approved" and "Approval state: approved" in md


def test_cleanup_retries_without_recreating_run(proposed, monkeypatch):
    s, t, d = proposed
    rid = d["run_id"]
    assert not s.purge(0)
    s.reject(rid, "op")
    path = s.store.directory / "engine-runs" / rid
    with s._lock(rid):
        assert not s.purge(0)
    with monkeypatch.context() as patch:
        patch.setattr(store, "time", SimpleNamespace(time=lambda: s.store.run(rid)["created"]))
        assert s.purge(0) == []

    def crash(folder):
        (folder / "report.json").unlink()
        raise OSError

    with monkeypatch.context() as patch:
        patch.setattr(store.shutil, "rmtree", crash)
        with pytest.raises(Refused, match="cleanup_pending"):
            s.purge(0)
    assert path.exists()
    with pytest.raises(Refused, match="unknown_run"):
        s.report(rid)
    assert store.Store(s.store.directory).purge(5000) == [rid]
    assert not path.exists() and not s.purge(0)
    with s.store.transaction() as db:
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert db.execute("SELECT bound FROM permissions").fetchone()[0] == rid
        assert db.execute("SELECT count(*) FROM business_events").fetchone()[0] == 0
    assert t.boundary.attempts == 1


def _sweep(root, conn):
    db = store.Store(root)
    conn.send(db.purge(0))
    conn.close()


def test_purge_against_active_reverify(proposed, monkeypatch):
    s, t, d = proposed
    rid = d["run_id"]
    approve(s, d)
    run(s.execute(rid))
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe(False)
    original = report.export

    def interleave(path, doc):
        worker = ctx.Process(target=_sweep, args=(s.store.directory, child))
        worker.start()
        assert parent.poll(30) and parent.recv() == []
        worker.join(30)
        assert worker.exitcode == 0
        original(path, doc)

    monkeypatch.setattr(report, "export", interleave)
    result = run(s.reverify(rid))
    assert len(result["verifications"]) == 2 and t.boundary.attempts == 1


def test_competing_publications(proposed, monkeypatch):
    s, _, d = proposed
    rid = d["run_id"]
    captured, release = threading.Event(), threading.Event()
    original = report.export

    def pause(path, doc):
        if doc["approval"]["state"] == "proposed":
            captured.set()
            assert release.wait(10)
        original(path, doc)

    monkeypatch.setattr(report, "export", pause)
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(s.report, rid)
        assert captured.wait(10)
        later = pool.submit(approve, s, d)
        release.set()
        assert first.result()["approval"]["state"] == "proposed"
        assert later.result()["approval"]["state"] == "approved"
    assert report.read_pair(s.store.directory / "engine-runs" / rid)[0]["approval"]["state"] == "approved"


def test_v2_orphans_roll_back(tmp_path):
    with closing(sqlite3.connect(tmp_path / "engine.sqlite")) as db:
        db.executescript(store.DDL + store.JOURNAL + "PRAGMA user_version=2;")
        db.execute("INSERT INTO verifications VALUES(30,'missing','{}')")
        db.commit()
        with pytest.raises(Refused, match="orphan_state"):
            store.Store(tmp_path)
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        db.execute("INSERT INTO runs VALUES('missing','t','s','old',0,'{}')")
        db.commit()
        upgraded = store.Store(tmp_path)
        assert json.loads(upgraded.snapshot("missing").verifications[0]) == {}
        assert db.execute("SELECT seq FROM verifications").fetchone() == (30,)
        with pytest.raises(sqlite3.IntegrityError):
            upgraded.add_verification("absent", {})


def test_purge_refuses_pending_phases_and_busy_reader(proposed):
    s, t, d = proposed
    rid = d["run_id"]
    assert not s.purge(0)
    approve(s, d)
    assert not s.purge(0)
    s.store.transition(rid, "approved", "claimed")
    assert not s.purge(0)
    with s._lock(rid), pytest.raises(Refused, match="run_busy"):
        s.report(rid)
    s.store.transition(rid, "claimed", "unconfirmed")
    assert not s.purge(0) and t.boundary.attempts == 1
    assert s.report(rid)["approval"]["state"] == "unconfirmed"
