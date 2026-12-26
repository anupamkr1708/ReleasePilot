import json
import os
import sqlite3
import stat
from contextlib import closing
from dataclasses import replace

import pytest

from releasepilot.engine import evidence
from releasepilot.engine.errors import Refused
from releasepilot.engine.spec import load

from .engine_support import run, service, target
from .test_engine_service import approve, rules

CANARY = "PRIVATE_hidden_946"


def test_private_diff_and_rebuilt_exports(tmp_path):
    with target("inventory", tmp_path / CANARY, defect=True) as t:
        artifact = t.profile.parent / "reviewed/rules.json"
        artifact.write_text(json.dumps({"units_multiplier": 1, "comment": CANARY}))
        s, _ = service(tmp_path, t, "inventory")
        d = run(t.verify(s, "reserve-widgets"))
        rid = d["run_id"]
        record = s.store.run(rid)["record"]
        assert CANARY not in json.dumps(record) and CANARY not in json.dumps(s.store.operation(rid))
        assert CANARY in s.review(rid)
        review = s.store.directory / "reviews" / (d["proposal"]["review_sha256"] + ".diff")
        if os.name == "posix":
            assert stat.S_IMODE(review.stat().st_mode) == 0o600
            assert stat.S_IMODE(review.parent.stat().st_mode) == 0o700
        s.report(rid)
        for f in (s.store.directory / "engine-runs" / rid).iterdir():
            text = f.read_text()
            assert all(
                x not in text
                for x in (CANARY, d["operation_id"], d["correlation_id"], "rules.json", "dry_run")
            )
        approve(s, d)
        review.write_text("changed")
        with pytest.raises(Refused, match="review_unavailable"):
            run(s.execute(rid))
        assert rules(t) == 2


def test_private_canaries_do_not_persist(tmp_path, monkeypatch):
    with target("billing", tmp_path) as t:
        fetch = evidence.fetch

        async def nested(pin, path, *args, **kwargs):
            code, data = await fetch(pin, path, *args, **kwargs)
            if path.startswith("/v1/"):
                raw = json.loads(data)
                raw["headers"] = {"token": CANARY}
                raw["data"][0]["nested"] = [CANARY]
                data = json.dumps(raw).encode()
            return code, data

        monkeypatch.setattr(evidence, "fetch", nested)

        def perturb(session):
            observe = session.observe

            async def page():
                result = await observe()
                return replace(result, nodes=(*result.nodes, session.node("status", CANARY, "e999")))

            session.observe = page

        s, _ = service(tmp_path, t, "billing", extra=perturb)
        report = run(t.verify(s, "team-plan", review=load(t.profile).sha256))
        assert report["verdict"] == "pass"
        rid = report["run_id"]
        assert s.reconcile_business(rid)["original_verification"]["verdict"] == "pass"
        with closing(sqlite3.connect(s.store.path)) as db:
            assert CANARY not in " ".join(db.iterdump())
        assert CANARY not in json.dumps(s.report(rid))
        assert all(CANARY not in f.read_text() for f in (s.store.directory / "engine-runs" / rid).iterdir())


def test_diagnostics_are_codes(tmp_path):
    with target("inventory", tmp_path) as t:

        def fail(session):
            async def observe():
                raise RuntimeError(CANARY)

            session.observe = observe

        s, _ = service(tmp_path, t, "inventory", extra=fail)
        report = run(t.verify(s, "reserve-widgets"))
        assert report["reason_code"] == "browser_failure"
        assert CANARY not in json.dumps(s.report(report["run_id"]))
