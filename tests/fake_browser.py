"""A Browser adapter for offline tests: a tiny form model that sends real HTTP to the fixtures.

It exercises the runner, evidence adapters and state machine without Chromium. It says
nothing about how a real page behaves; tests/test_engine_browser.py covers that.
"""

from contextlib import asynccontextmanager

import httpx

from releasepilot.engine.browser import Request
from releasepilot.engine.snapshot import Node, Page


class FakeSession:
    def __init__(self, app, origin):
        self.app, self.origin, self.url = app, origin, origin
        self.values, self.output, self.log, self.clicks = {}, {}, [], []
        self.fail_click = None  # "before" or "after": the reply is lost around the request

    async def navigate(self, url):
        self.url = url

    def node(self, role, name, ref=None, value=None, disabled=False):
        return Node(role, name, ref, value, disabled)

    async def observe(self):
        n = self.node
        if self.app == "inventory":
            nodes = [
                n("combobox", "Item", "e1"),
                n("textbox", "Units to reserve", "e2"),
                n("button", "Reserve stock", "e3"),
                n("status", "Reserved units", "e4", self.output.get("reserved")),
            ]
        else:
            nodes = [
                n("textbox", "Account ID", "e1"),
                n("textbox", "Purchase order reference", "e2"),
                n("radio", "Starter", "e3"),
                n("radio", "Team", "e4"),
                n("button", "Review order", "e5"),
            ]
            if "quoted" in self.output:
                nodes += [
                    n("status", "Quoted price", "e6", self.output["quoted"]),
                    n("button", "Confirm subscription", "e7"),
                    n("status", "Subscription state", "e8", self.output.get("state")),
                ]
        return Page(self.url, tuple(nodes))

    async def select(self, ref, value):
        self.values[ref] = value

    async def fill(self, ref, text):
        self.values[ref] = text

    async def _post(self, path, body):
        async with httpx.AsyncClient(base_url=self.origin, trust_env=False, timeout=5) as client:
            response = await client.post(path, json=body)
        self.log.append(Request("POST", self.origin + path, response.status_code))
        return response

    async def click(self, ref):
        self.clicks.append(ref)
        if self.app == "inventory" and ref == "e3":
            if self.fail_click == "before":
                raise ConnectionError("lost")
            reference = self.url.split("ref=")[1]
            r = await self._post(
                "/api/reservations",
                {"sku": self.values["e1"], "units": int(self.values["e2"]), "reference": reference},
            )
            self.output["reserved"] = str(r.json()["units"]) if r.is_success else "failed"
            if self.fail_click == "after":
                raise ConnectionError("lost")
        elif ref in ("e3", "e4"):
            self.values["plan"] = "starter" if ref == "e3" else "team"
        elif ref == "e5":
            self.output["quoted"] = str({"starter": 900, "team": 4900}[self.values["plan"]])
        elif ref == "e7":
            r = await self._post(
                "/v1/subscriptions",
                {
                    "account": self.values["e1"],
                    "plan": self.values["plan"],
                    "po_reference": self.values["e2"],
                },
            )
            self.output["state"] = "active" if r.is_success else "failed"

    async def requests(self):
        return list(self.log)


class FakeBrowser:
    def __init__(self, app, fail_click=None, extra=None):
        self.app, self.fail_click, self.sessions, self.extra = app, fail_click, [], extra

    @asynccontextmanager
    async def open(self, pins, tool_seconds=12):
        session = FakeSession(self.app, str(pins[0].origin))
        session.fail_click = self.fail_click
        if self.extra:
            self.extra(session)
        self.sessions.append(session)
        yield session
