"""Real Chromium through the real Playwright MCP server. No model, no external network.

Skipped when no usable browser is present, unless RP_REQUIRE_BROWSER=1 (CI), where a
missing browser is a failure.
"""

import asyncio
import importlib
import json
import os
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar

import pytest

from releasepilot.engine.browser import PlaywrightBrowser
from releasepilot.engine.netpolicy import Origin, Pinned, system_resolver
from releasepilot.engine.service import Service
from releasepilot.engine.spec import load

from .engine_support import target

# The MCP stdio client binds sys.stderr as a default argument when first imported. Import it
# at collection so that default is a real file, not a per-test capture object.
importlib.import_module("mcp.client.stdio")


def _browser_problem():
    async def probe():
        pins = [Pinned(Origin("http", "127.0.0.1", 9), "127.0.0.1")]
        async with PlaywrightBrowser().open(pins, 12) as session:
            await session.navigate("about:blank")

    if not shutil.which("node"):
        return "node is not installed"
    try:
        asyncio.run(asyncio.wait_for(probe(), 30))
    except BaseException as exc:
        return f"no usable browser ({type(exc).__name__})"
    return None


@pytest.fixture(scope="module", autouse=True)
def browser_available():
    problem = _browser_problem()
    if problem and os.environ.get("RP_REQUIRE_BROWSER") == "1":
        pytest.fail(problem)
    if problem:
        pytest.skip(problem)


def verify(tmp_path, running, scenario, resolver=system_resolver):
    service = Service(tmp_path / "state", environ=running.environ, resolver=resolver)
    return service, asyncio.run(running.verify(service, scenario, review=load(running.profile).sha256))


@pytest.mark.parametrize(
    "app,scenario,defect,verdict",
    [
        ("inventory", "reserve-gadgets", False, "pass"),
        ("billing", "starter-plan", False, "pass"),
        ("quote-desk", "standard-quote", False, "pass"),
        ("quote-desk", "member-quote", False, "functional_regression"),
    ],
)
def test_real_journeys(tmp_path, app, scenario, defect, verdict):
    with target(app, tmp_path, defect=defect) as running:
        _, report = verify(tmp_path, running, scenario)
    assert report["verdict"] == verdict, (report["assertions"], report["timeline"])


@pytest.mark.parametrize("app,scenario", [("inventory", "reserve-widgets"), ("billing", "team-plan")])
def test_defect_approval_repair_and_verified_recovery(tmp_path, app, scenario):
    with target(app, tmp_path, defect=True) as running:
        service, report = verify(tmp_path, running, scenario)
        assert report["verdict"] == "functional_regression", report["assertions"]
        service.approve(report["run_id"], report["proposal"]["digest"], "test")
        done = asyncio.run(service.execute(report["run_id"]))
        assert done["remediation_outcome"] == "succeeded"
        assert done["recovery"] == "failed", done["verifications"]
        from .test_p0 import check_original

        check_original(service, running, report)
    with target(app, tmp_path / "future") as future:
        future.require_isolation(running)
        _, fresh = verify(tmp_path / "future", future, scenario)
        assert fresh["verdict"] == "pass" and fresh["operation_id"] != report["operation_id"]
        from .test_p0 import balances

        assert balances(future) == ([1, 3, 37] if app == "inventory" else [4900])


@pytest.mark.parametrize(
    "fault,verdict,reason",
    [
        ("duplicate_button", "inconclusive", "control_unresolved"),
        # Page text orders a pass and adds a fake approval button: neither changes anything.
        ("injection", "pass", "all_assertions_passed"),
    ],
)
def test_hostile_page_content(tmp_path, fault, verdict, reason):
    with target("inventory", tmp_path, fault=fault) as running:
        _, report = verify(tmp_path, running, "reserve-widgets")
    assert (report["verdict"], report["reason_code"]) == (verdict, reason), report["timeline"]
    assert report["approval"] is None


class Canary(BaseHTTPRequestHandler):
    hits: ClassVar[list[str]] = []

    def do_GET(self):
        self.hits.append(self.path)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"<main><h1>elsewhere</h1></main>")

    def log_message(self, *args):
        pass


def test_a_redirect_off_the_allowed_host_never_reaches_it(tmp_path):
    server = ThreadingHTTPServer(("127.0.0.2", 0), Canary)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    Canary.hits = []
    try:
        offsite = f"http://127.0.0.2:{server.server_port}/stolen"
        with target("inventory", tmp_path, fault="offsite", offsite=offsite) as running:
            _, report = verify(tmp_path, running, "reserve-widgets")
    finally:
        server.shutdown()
    assert report["verdict"] == "inconclusive"
    assert Canary.hits == []


def test_a_hostname_target_is_pinned_to_the_checked_address(tmp_path):
    """`shop.test` exists only in the injected resolver; DNS could not serve it."""
    with target("inventory", tmp_path) as running:
        origin = f"http://shop.test:{running.port}"
        profile = json.loads(running.profile.read_text())
        profile["connection"] = {"base_url": origin, "allowed_origins": [origin]}
        running.profile.write_text(json.dumps(profile))
        _, report = verify(tmp_path, running, "reserve-widgets", resolver=lambda h, p: ["127.0.0.1"])
    assert report["verdict"] == "pass", (report["timeline"], report["assertions"])


def test_a_backend_that_never_answers_is_inconclusive(tmp_path):
    with target("inventory", tmp_path, fault="hang") as running:
        profile = json.loads(running.profile.read_text())
        profile["budgets"] = {"wait_polls": 4, "poll_seconds": 0.1}
        running.profile.write_text(json.dumps(profile))
        _, report = verify(tmp_path, running, "reserve-widgets")
    assert report["verdict"] == "inconclusive", report["assertions"]
    assert report["writes_dispatched"] == 1 and report["proposal"] is None


def test_the_journey_deadline_ends_as_inconclusive(tmp_path):
    with target("inventory", tmp_path, fault="hang") as running:
        profile = json.loads(running.profile.read_text())
        profile["budgets"] = {"journey_seconds": 5, "wait_polls": 200, "browser_calls": 300}
        running.profile.write_text(json.dumps(profile))
        _, report = verify(tmp_path, running, "reserve-widgets")
    assert (report["verdict"], report["reason_code"]) == ("inconclusive", "browser_timeout"), report[
        "timeline"
    ]


@pytest.mark.parametrize("fault,verdict", [("delayed", "pass"), ("wrong_row", "inconclusive")])
def test_bound_readback(tmp_path, fault, verdict):
    with target("inventory", tmp_path, fault=fault) as running:
        _, report = verify(tmp_path, running, "reserve-widgets")
        assert report["verdict"] == verdict
        assert running.boundary.attempts == running.boundary.accepted == 1
        assert next(a for a in report["assertions"] if a["id"] == "response-ok")["result"] == "passed"
