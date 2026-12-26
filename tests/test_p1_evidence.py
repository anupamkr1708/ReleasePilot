"""Independent perturbations of transport, observation and compiler inputs."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from releasepilot.engine import evidence
from releasepilot.engine.browser import McpSession, Request
from releasepilot.engine.errors import ConfigError
from releasepilot.engine.spec import RestSource, load

from .engine_support import run, service, target


@pytest.mark.parametrize(
    "mode,verdict",
    [
        ("duplicate", "inconclusive"),
        ("pending", "inconclusive"),
        ("foreign", "inconclusive"),
        ("unrelated", "pass"),
        ("prior", "pass"),
        ("changed", "inconclusive"),
        ("receipt", "inconclusive"),
        ("query", "inconclusive"),
        ("wrong_status", "inconclusive"),
    ],
)
def test_window_and_proof(tmp_path, mode, verdict):
    with target("billing", tmp_path) as t:

        def perturb(session):
            prior = Request("POST", session.origin + "/v1/subscriptions", 500)
            if mode in ("prior", "changed"):
                session.log.append(prior)
            post = session._post

            async def wrapped(*args):
                response = await post(*args)
                req = session.log[-1]
                if mode == "duplicate":
                    session.log.insert(0, prior)
                if mode == "pending":
                    session.log.append(replace(req, status=None))
                if mode == "changed":
                    session.log.reverse()
                if mode == "query":
                    session.log[-1] = replace(req, url=req.url + "?other=1")
                if mode == "wrong_status":
                    session.log[-1] = replace(req, status=503)
                if mode in ("foreign", "unrelated"):
                    session.log.insert(0, replace(req, url="http://127.0.0.1:9/v1/subscriptions"))
                    if mode == "foreign":
                        session.log.pop()
                if mode == "receipt":
                    next(iter(t.boundary.receipts.values()))["operation"] = "different"
                return response

            session._post = wrapped

        s, _ = service(tmp_path, t, "billing", extra=perturb)
        report = run(t.verify(s, "team-plan"))
        assert report["verdict"] == verdict
        assert report["dispatch_outcome"] == "confirmed_committed"
        assert t.boundary.attempts == t.boundary.accepted == 1


def test_pinned_network_format():
    async def call(*args):
        return SimpleNamespace(
            isError=False,
            content=[
                SimpleNamespace(
                    type="text",
                    text="\n".join(
                        "[POST] http://localhost/a" + value
                        for value in ["", " => [200] OK", " => [FAILED] x", " => [20x]", " => [500] error"]
                    ),
                )
            ],
        )

    requests = run(McpSession(SimpleNamespace(call_tool=call), 2).requests())
    assert [x.status for x in requests] == [None, 200, None, None, 500]


@pytest.mark.parametrize(
    "fault,verdict,reads,detail",
    [
        ("delayed", "pass", 2, None),
        ("evidence_down", "inconclusive", 3, "visibility_pending"),
        ("wrong_row", "inconclusive", 1, "identity_mismatch"),
        ("drop_write", "functional_regression", 1, "declared_absent"),
    ],
)
def test_bounded_observations(tmp_path, fault, verdict, reads, detail):
    with target("inventory", tmp_path, fault=fault) as t:
        s, b = service(tmp_path, t, "inventory")
        report = run(t.verify(s, "reserve-widgets"))
        api = next(x for x in report["evidence"] if x["ref"] == "reservation_api")
        assert (report["verdict"], api["provenance"]["reads"], api["detail"]) == (verdict, reads, detail)
        assert len(b.sessions) == t.boundary.attempts == 1


def test_cancel_observation(monkeypatch):
    async def cancel(*args):
        raise asyncio.CancelledError

    monkeypatch.setattr(evidence.RestReadOnly, "_read", cancel)
    with pytest.raises(asyncio.CancelledError):
        run(evidence.RestReadOnly().collect("x", RestSource(id="x", adapter="rest", path="/"), None))


@pytest.mark.parametrize(
    "change",
    [
        lambda p, s: s.update(entry="/?ref=other"),
        lambda p, s: s.update(entry="/?x=1&x=2"),
        lambda p, s: s["assertions"][-1].update(offset=True),
        lambda p, s: s["assertions"][-1]["expected_from"].update(evidence="stock"),
        lambda p, s: s["assertions"][-1]["expected_from"].update(
            evidence="response:submit", pointer="/other"
        ),
        lambda p, s: s["assertions"][-1]["expected_from"].update(pointer="/~2"),
        lambda p, s: s["assertions"][-1]["expected_from"].update(evidence="ui", pointer="/reserved/bad"),
        lambda p, s: s["steps"][0].update(action="eval"),
        lambda p, s: s["ui_fields"]["reserved"].update(
            locator={"role": "status", "template": "{a} }", "fields": [{"name": "a", "type": "string"}]}
        ),
        lambda p, s: p["health"].update(pointer="non-pointer"),
        lambda p, s: p["evidence_sources"][0]["absent"].update(pointer="/~"),
        lambda p, s: p["evidence_sources"][0].update(identity={"/reference": "payload.missing"}),
        lambda p, s: s["mutation"]["payload"].update(units=999),
    ],
)
def test_compile_before_interaction(tmp_path, change):
    with target("inventory", tmp_path) as t:
        engine, browser = service(tmp_path, t, "inventory")
        grant = t.authorize(engine.store.directory, "reserve-widgets")
        file = t.profile.parent / "scenarios/reserve-widgets.json"
        p, s = json.loads(t.profile.read_text()), json.loads(file.read_text())
        change(p, s)
        t.profile.write_text(json.dumps(p))
        file.write_text(json.dumps(s))
        with pytest.raises(ConfigError):
            run(engine.verify(t.profile, "reserve-widgets", grant_id=grant))
        assert not browser.sessions and not t.boundary.attempts


def test_unusual_field_name_and_root(tmp_path):
    with target("inventory", tmp_path) as t:
        file = t.profile.parent / "scenarios/reserve-widgets.json"
        s = json.loads(file.read_text())
        s["ui_fields"]["Odd-2"] = s["ui_fields"].pop("reserved")
        s["assertions"][6]["pointer"] = "/Odd-2"
        s["assertions"].append({"id": "root", "evidence": "stock", "pointer": "", "op": "exists"})
        file.write_text(json.dumps(s))
        assert load(t.profile).scenario("reserve-widgets")
