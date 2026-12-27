"""Cancellation, remaining budgets and bounded database work."""

import asyncio
import sqlite3
import threading
from contextlib import closing
from types import SimpleNamespace

import pytest

from releasepilot.engine import budget
from releasepilot.engine.errors import Refused
from releasepilot.engine.journey import Journey
from releasepilot.engine.service import Service

from .engine_support import run, service, target
from .fake_browser import FakeSession


def test_monotonic_remaining_and_invalid(tmp_path, monkeypatch):
    clock = [10.0]
    monkeypatch.setattr(budget, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    with budget.command(4):
        clock[0] += 3
        with budget.command(20):
            assert budget.remaining(9) == 1
        clock[0] += 1
        with pytest.raises(Refused, match="command_deadline"):
            budget.remaining(5)
    with pytest.raises(Refused, match="invalid_budget"):
        Service(tmp_path, command_seconds=float("nan"))


def test_cancelled_health_settles_only_prepared(tmp_path, monkeypatch):
    async def scenario():
        with target("inventory", tmp_path) as t:
            s, b = service(tmp_path, t, "inventory")
            started = asyncio.Event()

            async def stall(_):
                started.set()
                await asyncio.Event().wait()

            monkeypatch.setattr(Journey, "healthy", stall)
            task = asyncio.create_task(t.verify(s, "reserve-widgets"))
            await asyncio.wait_for(started.wait(), 15)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not s.store.pending() and not b.sessions and not t.boundary.attempts
            with s.store.transaction() as db:
                assert db.execute("SELECT state FROM business").fetchone()[0] == "confirmed_not_executed"

    run(scenario())


def test_elapsed_before_browser(tmp_path, monkeypatch):
    async def stall(_):
        await asyncio.Event().wait()

    monkeypatch.setattr(Journey, "healthy", stall)
    with target("inventory", tmp_path) as t:
        s, b = service(tmp_path, t, "inventory")
        s.command_seconds = 1
        with pytest.raises(Refused, match="command_deadline"):
            run(t.verify(s, "reserve-widgets"))
        assert not b.sessions and t.boundary.attempts == 0


def test_delayed_commit_after_client_timeout_is_observed_once(tmp_path, monkeypatch):
    async def scenario():
        with target("inventory", tmp_path) as t:
            s, _ = service(tmp_path, t, "inventory")
            entered = asyncio.Event()
            resume = asyncio.Event()
            original = FakeSession.click
            server = []

            async def click(session, ref):
                async def finish():
                    await resume.wait()
                    await original(session, ref)

                server.append(asyncio.create_task(finish()))
                entered.set()
                await asyncio.Event().wait()

            monkeypatch.setattr(FakeSession, "click", click)
            task = asyncio.create_task(t.verify(s, "reserve-widgets"))
            await asyncio.wait_for(entered.wait(), 25)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(task, 0.02)
            [rid] = s.store.pending()
            assert s.store.business(rid)["state"] == "dispatch_intent"
            resume.set()
            await asyncio.wait_for(server[0], 12)
            for _ in range(2):
                report = s.reconcile_business(rid)
                assert report["dispatch_outcome"] == "confirmed_committed"
                assert report["original_verification"]["verdict"] == "inconclusive"
            assert t.boundary.accepted == t.boundary.attempts == 1

    run(scenario())


def test_interrupt_long_query_without_blocking_loop():
    started, finished = threading.Event(), threading.Event()

    def query():
        with closing(sqlite3.connect(":memory:")) as db:
            budget.constrain(db, 2048)
            started.set()
            try:
                db.execute(
                    "WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n) SELECT sum(x) FROM n"
                )
            finally:
                finished.set()

    async def scenario():
        with budget.command(2):
            task = asyncio.create_task(budget.blocking(query))
            while not started.is_set():
                await asyncio.sleep(0.001)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert finished.is_set()

    run(scenario())


def test_sql_limit_applies_before_fetch():
    with closing(sqlite3.connect(":memory:")) as db:
        budget.constrain(db, 1024)
        with pytest.raises(sqlite3.DataError):
            db.execute("SELECT zeroblob(1000000)").fetchone()


def test_busy_writer_drains(tmp_path):
    s = Service(tmp_path)

    async def scenario():
        with s.store.transaction(), budget.command(0.25):
            task = asyncio.create_task(budget.blocking(s.store.abandon_prepared, "absent"))
            await asyncio.sleep(0.01)
            assert not task.done()
            with pytest.raises(Refused, match="command_deadline"):
                await asyncio.wait_for(task, 1)

    run(scenario())


def test_dns_cap(monkeypatch):
    import subprocess

    from releasepilot.engine.netpolicy import PolicyError, system_resolver

    def stall(args, *, timeout, stderr):
        assert 0 < timeout <= 0.5
        raise subprocess.TimeoutExpired(args, timeout)

    monkeypatch.setattr(subprocess, "check_output", stall)
    with budget.command(0.5), pytest.raises(PolicyError):
        system_resolver("example.invalid", 80)
