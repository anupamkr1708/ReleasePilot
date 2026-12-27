"""Only test disposable engine instances. Never load a user's deployment."""

import argparse
import os
import sqlite3
from contextlib import closing

import pytest

from releasepilot.engine import cli
from releasepilot.engine import recovery as r
from releasepilot.engine.errors import Refused
from releasepilot.engine.store import SCHEMA, Store
from scripts.p2_drill import rehearse

from .engine_support import run


def test_lifecycle_and_replay(tmp_path):
    result = run(rehearse(tmp_path))
    assert len(result["states"]) == 8 and result["automatic_dispatches"] == 0


def test_cli_archive(tmp_path, monkeypatch, capsys):
    src, snap, dst = (tmp_path / p for p in ("state", "snap", "copy"))
    monkeypatch.setenv("RP_STATE", str(src))
    Store(src)
    parser = argparse.ArgumentParser()
    cli.register(parser.add_subparsers())

    def call(*args):
        return cli.run(parser.parse_args(["target", *map(str, args)]))

    assert call("backup", snap) == call("check-backup", snap) == call("restore", snap, dst) == 0
    assert call("restore", snap, dst) == 2
    assert "quarantined" in capsys.readouterr().out
    assert Store(dst).archived
    with pytest.raises(Refused, match="sealed_archive"):
        Store(snap)
    with pytest.raises(Refused, match="quarantined"):
        Store(dst).purge(0)
    with pytest.raises(sqlite3.OperationalError), Store(dst).transaction(reading=True) as db:
        db.execute("DELETE FROM custody")
    with pytest.raises(Refused):
        r.backup(dst, tmp_path / "again")


@pytest.mark.parametrize(
    "damage", ["new_schema", "data", "manifest", "extra", "conflict", "authority", "orphan"]
)
def test_corruption_and_collisions(tmp_path, damage):
    src, snap, dst = (tmp_path / p for p in ("state", "snap", "copy"))
    Store(src)
    r.backup(src, snap)
    if damage == "extra":
        (snap / "unsupported").touch()
    elif damage == "manifest":
        (snap / r.META).write_bytes(b"{}")
    elif damage == "data":
        (snap / r.DB).write_bytes(b"damaged")
    elif damage == "conflict":
        dst.mkdir()
    else:
        with closing(sqlite3.connect(snap / r.DB)) as db:
            db.execute(
                {
                    "new_schema": f"PRAGMA user_version={SCHEMA + 1}",
                    "authority": "UPDATE custody SET archived=0",
                    "orphan": "INSERT INTO verifications VALUES(3,'absent','{}')",
                }[damage]
            )
            db.commit()
    with pytest.raises(Refused):
        r.restore(snap, dst)
    assert dst.exists() == (damage == "conflict") and Store(src).archived is False


def test_required_review_and_repeated_restore(proposed, tmp_path):
    s, t, d = proposed
    snap = tmp_path / "snap"
    r.backup(s.store.directory, snap)
    for name in ("one", "two"):
        dst = tmp_path / name
        r.restore(snap, dst)
        assert Store(dst).snapshot(d["run_id"]) == s.store.snapshot(d["run_id"])
        with pytest.raises(Refused, match="quarantined"):
            t.authorize(dst, "reserve-widgets")
    (next((snap / "reviews").iterdir())).unlink()
    with pytest.raises(Refused):
        r.verify(snap)
    assert t.boundary.attempts == 1


def test_online_writer(tmp_path):
    src, snap, dst = (tmp_path / p for p in ("state", "snap", "copy"))
    store = Store(src)
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    with store.transaction() as writer:
        writer.execute("INSERT INTO cleanup VALUES('later')")
        r.backup(src, snap)
    assert r.restore(snap, dst)["counts"]["cleanup"] == 0
    with store.transaction() as db:
        assert db.execute("SELECT * FROM cleanup").fetchone()[0] == "later"


def test_interruption(tmp_path, monkeypatch):
    src, snap, dst = (tmp_path / p for p in ("state", "snap", "copy"))
    Store(src)

    def fail(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as ctx, pytest.raises(KeyboardInterrupt):
        ctx.setattr(r, "_publish", fail)
        r.backup(src, snap)
    assert not snap.exists()
    r.backup(src, snap)
    with monkeypatch.context() as ctx, pytest.raises(KeyboardInterrupt):
        ctx.setattr(r, "_publish", fail)
        r.restore(snap, dst)
    assert not dst.exists() and not list(tmp_path.glob(".rp-private-*"))
    if os.name == "posix":
        alias = tmp_path / "alias"
        alias.symlink_to(snap)
        with pytest.raises(Refused):
            r.verify(alias)
        (snap / r.DB).chmod(0o644)
        with pytest.raises(Refused):
            r.verify(snap)
