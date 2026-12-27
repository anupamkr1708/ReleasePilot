"""Recovery rehearsal restricted to disposable, synthetic inventory and a browser double."""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from releasepilot.engine.errors import Refused
from releasepilot.engine.recovery import backup, restore, verify
from releasepilot.engine.service import Service
from targets.harness import target
from tests.fake_browser import FakeBrowser


async def rehearse(root: Path) -> dict[str, Any]:
    live, archive, copy = (root / name for name in ("source", "backup", "restored"))
    scenario = "reserve-widgets"
    states = {}
    with target("inventory", root, defect=True) as t:
        s = Service(live, environ=t.environ, browser=FakeBrowser("inventory"))
        for state in ("approved", "claimed", "expired", "rejected"):
            doc = await t.verify(s, scenario)
            rid = doc["run_id"]
            if state in ("approved", "claimed"):
                s.approve(rid, doc["proposal"]["digest"], "drill")
                if state == "claimed":
                    s.store.transition(rid, "approved", "claimed")
            elif state == "expired":
                s.store.transition(rid, "proposed", "expired")
            else:
                s.reject(rid, "drill")
            assert s.store.operation(rid)["state"] == state
            states[state] = rid
        for state in ("prepared", "dispatch_intent", "unknown"):
            grant_id = t.authorize(live, scenario)
            rid = str(uuid.uuid4())
            record = dict(
                run_id=rid,
                verdict="inconclusive",
                reason_code="interrupted",
                writes_dispatched=None,
                write_uncertain=True,
            )
            grant = s.store.prepare(grant_id, record, t.profile, lambda _: None)
            if state != "prepared":
                s.store.dispatch(rid, grant, {}, lambda _: None)
            if state == "unknown":
                s.store.finish(record, False)
            assert s.store.business(rid)["state"] == state
            states[state] = rid
        assert s.store.business(states["approved"])["state"] == "confirmed_committed"
        history = {k: s.store.snapshot(v) for k, v in states.items()}
        fresh = t.authorize(live, scenario)
        start = time.monotonic()
        meta = backup(live, archive)
        elapsed = time.monotonic() - start
        assert verify(archive) == meta
        after = await s.verify(t.profile, scenario, grant_id=fresh)
        assert after["dispatch_outcome"] == "confirmed_committed"
        attempts = t.boundary.attempts
        assert attempts == t.boundary.accepted == 5
        begin = time.monotonic()
        assert restore(archive, copy) == meta
        duration = time.monotonic() - begin
        old = Service(copy, environ=t.environ, browser=FakeBrowser("inventory"))
        assert old.report(states["approved"])["approval"]["state"] == "approved"
        assert old.report(states["claimed"])["approval"]["state"] == "claimed"
        assert history == {k: old.store.snapshot(v) for k, v in states.items()}
        assert s.store.business(after["run_id"]) and not old.store.business(after["run_id"])
        for request in (old.verify(t.profile, scenario, grant_id=fresh), old.execute(states["approved"])):
            try:
                await request
            except Refused as exc:
                assert exc.code == "quarantined"
            else:
                raise AssertionError("restored authority")
        assert t.boundary.attempts == attempts
        return dict(
            schema="releasepilot.drill/1",
            states=sorted([*states, "completed"]),
            backup_s=elapsed,
            restore_s=duration,
            bytes=meta["bytes"],
            snapshot_utc=meta["snapshot_utc"],
            history_equal=True,
            missing_later_commits=1,
            age_s=(datetime.now(UTC) - datetime.fromisoformat(meta["snapshot_utc"])).total_seconds(),
            automatic_dispatches=t.boundary.attempts - attempts,
            restored_refusals=2,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    with tempfile.TemporaryDirectory() as tmp:
        result = asyncio.run(rehearse(Path(tmp)))
        with parser.parse_args().out.open("x") as f:
            json.dump(result, f, indent=2)
        print(json.dumps(result))
