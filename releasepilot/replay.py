"""Synthetic MCP I/O. Planner mocks share the normal fallback and validation paths.

The fake page mirrors target-app/frontend: the same variants, the same preview/final
split and the same Idempotency-Key behavior, so the journey code under test is the
production code. A backend object stands in for the server: MemoryBackend here for
fixtures, and the real FastAPI + SQLite app in tests (tests/helpers.py).
Mocked providers and the simulated planner demonstrate plumbing only. They are not
evidence of what a hosted model does.
"""
import hashlib
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS
from urllib.parse import parse_qs, urlparse
from .browser import REQUIRED, journey
from langchain_core.messages import AIMessage
from .contract import Pick
from .core import Action, ROOT, T
from .model import decide

DATA = json.loads((ROOT / "fixtures/observations.json").read_text())["cases"]
CID = "c" * 64
PRICES = {"standard": 100, "member": 90}
# Mirror of target-app/frontend/variants.js; tests/test_target.py keeps them equal.
DESKS = {
    "desk": ("Customer type", "Preview estimate", "Request final quote", ["preview", "final"], None),
    "desk-reorder": ("Customer type", "Preview estimate", "Request final quote", ["final", "preview"], None),
    "desk-wording": ("Account category", "Check estimated price", "Get my final quote", ["preview", "final"], None),
    "desk-plain": (
        "Account type",
        "Just show me the price",
        "Lock in this price",
        ["final", "preview"],
        "Just show me the price only displays an estimate and saves nothing. Lock in this price creates and saves your final quote.",
    ),
    "desk-ambiguous": ("Customer type", "Continue", "Next", ["preview", "final"], None),
}
REF_SELECT, REF_FINAL, REF_PREVIEW = "e17", "e32", "e33"


class MemoryBackend:
    """In-memory stand-in with the server's idempotency semantics (fixtures only)."""

    def __init__(self, data):
        self.data, self.by_key_map, self.by_id_map = data, {}, {}

    def post(self, customer, key):
        status = self.data.get("http", 200)
        if status >= 400:
            return status, {}
        if key in self.by_key_map:
            quote = self.by_key_map[key]
            return (200, dict(quote)) if quote["customer"] == customer else (409, {})
        quote = {
            "id": hashlib.sha256(key.encode()).hexdigest()[:32],
            "customer": self.data.get("force_customer", customer),
            "amount": self.data["amount"],
            "currency": "INR",
        }
        self.by_key_map[key] = quote
        self.by_id_map[quote["id"]] = quote
        return 200, dict(quote)

    def by_key(self, key):
        return self.by_key_map.get(key)

    def by_id(self, quote_id):
        return self.by_id_map[quote_id]

    def estimate(self, customer):
        return 200, {"customer": customer, "amount": self.data["amount"], "currency": "INR"}


class Session:
    def __init__(self, data, backend):
        self.data, self.backend = data, backend
        self.selected = None
        self.heading = (
            f"Quote {'f' * 32} | standard | INR 100 | HTTP 200"
            if data.get("preload_receipt")
            else "Awaiting request"
        )
        self.posts, self.gets = [], []
        self.url = self.key = self.variant = None
        self.final_clicks = 0

    async def list_tools(self):
        return NS(
            tools=[
                NS(name=n, inputSchema={"properties": dict.fromkeys(keys)})
                for n, keys in REQUIRED.items()
            ]
        )

    def _render(self):
        query = parse_qs(urlparse(self.url).query)
        variant = query.get("ui", [None])[0]
        note = None
        if variant in DESKS:
            label, preview, final, order, note = DESKS[variant]
            buttons = {"preview": (preview, REF_PREVIEW), "final": (final, REF_FINAL)}
            ordered = [buttons[name] for name in order]
        else:
            label, button = (
                ("Account category", "Calculate price")
                if variant == "wording"
                else ("Customer type", "Request quote")
            )
            ordered = [(button, REF_FINAL)]
        options = ["Member", "Standard"] if variant == "layout" else ["Standard", "Member"]
        select = [f'    - combobox "{label}" [ref={REF_SELECT}]:'] + [
            f'      - option "{v}"' + (" [selected]" if v.lower() == self.selected else "")
            for v in options
        ]
        button_lines = [f'    - button "{name}" [ref={ref}]' for name, ref in ordered]
        form = button_lines + select if variant == "layout" else select + button_lines
        lines = ["- main [ref=e2]:", '  - heading "Quote desk" [level=1] [ref=e3]', "  - generic [ref=e4]:", *form]
        if note:
            lines.append(f"  - paragraph [ref=e40]: {note}")
        lines += ['  - region "Quote result" [ref=e8]:', f'    - heading "{self.heading}" [level=2] [ref=e43]']
        fence = chr(96) * 3
        return f"### Page\n- Page URL: {self.url}\n### Snapshot\n{fence}yaml\n" + "\n".join(lines) + f"\n{fence}"

    def _final(self):
        customer = self.selected
        status, quote = self.backend.post(customer, self.key)
        self.posts.append(status)
        faults = self.data
        if status >= 400:
            self.heading = f"Request failed | {customer} | HTTP {status}"
        elif faults.get("receipt_missing"):
            self.heading = "Request pending"
        elif faults.get("outcome_unknown") and self.final_clicks == 1:
            self.heading = "Request outcome unknown"
        else:
            shown = self.data.get("show_customer", quote["customer"])
            self.heading = f"Quote {quote['id']} | {shown} | INR {self.data['display']} | HTTP {status}"

    def _preview(self):
        customer = self.selected
        status, est = self.backend.estimate(customer)
        self.gets.append((customer, status))
        shown = self.data.get("force_customer", customer)
        if status >= 400:
            self.heading = f"Estimate failed | {customer} | HTTP {status}"
        else:
            self.heading = f"Estimate | {shown} | INR {self.data['display']} | HTTP {status}"

    async def call_tool(self, name, args):
        if self.data.get("browser_error"):
            raise TimeoutError()
        if name == "browser_navigate":
            self.url = args["url"]
            query = parse_qs(urlparse(self.url).query)
            self.key = query.get("rid", [None])[0]
        if name == "browser_select_option":
            self.selected = args["values"][0]
        if name == "browser_click" and self.selected:
            if args["ref"] == REF_FINAL:
                self.final_clicks += 1
                first = self.final_clicks == 1
                if first and self.data.get("lose_commit"):
                    raise TimeoutError()  # request never reached the server
                self._final()
                if first and self.data.get("lose_reply"):
                    raise TimeoutError()  # committed, but the tool reply was lost
                if first and self.data.get("tool_error_after_commit"):
                    return NS(isError=True, content=[NS(type="text", text="### Error\nclick failed")])
            elif args["ref"] == REF_PREVIEW:
                self._preview()
        if name == "browser_network_requests":
            lines = [f"[POST] {T['origin']}/api/quotes => [{s}] Response" for s in self.posts]
            lines += [
                f"[GET] {T['origin']}/api/estimate?customer={c} => [{s}] Response"
                for c, s in self.gets
            ]
            text = "### Result\n" + "\n".join(lines) if lines else ""
        else:
            text = self._render()
        return NS(isError=False, content=[NS(type="text", text=text)])


def simulated_choice(goal, payload, data):
    """A SCRIPTED stand-in for a model. It reads candidate names and notes, never variant ids.

    Returns the wire fields of contract rp.action.v2 (choice, effect, reason). It is a
    replay of validation and state transitions, not evidence of what a hosted model does.
    """
    want = "estimate_only" if "preview" in goal.lower() else "saves_quote"
    customer = "member" if "member" in goal else "standard"
    page = payload["page"]
    offered = payload["candidates"]
    if page["customer_selected"] != customer:
        box = next((c for c in offered if c["action"] == "select"), None)
        if box is None:
            return {"choice": "abstain", "effect": "none", "reason": "no_matching_control"}
        # The runner fixes the select value to the declared customer, so a model can no longer
        # choose another tier. The wrong-customer fixture is a backend/page fault instead.
        return {"choice": box["id"], "effect": "none", "reason": "none"}
    notes = " ".join(page.get("untrusted_page_notes", [])).lower()
    kinds = {}
    for c in offered:
        if c["action"] != "click":
            continue
        label = c["control"].lower()
        after = notes[notes.find(label) + len(label):][:80] if label in notes else ""
        if "estimate" in label or "preview" in label or "saves nothing" in after or "only displays" in after:
            kinds[c["id"]] = "estimate_only"
        elif "final" in label or "quote" in label or "creates" in after:
            kinds[c["id"]] = "saves_quote"
    matches = [i for i, k in kinds.items() if k == want]
    clicks = [c["id"] for c in offered if c["action"] == "click"]
    if data.get("misclick_once") and not data.get("_misclicked") and len(kinds) == 2:
        data["_misclicked"] = True
        wrong = next(i for i, k in kinds.items() if k != want)
        return {"choice": wrong, "effect": want, "reason": "none"}  # declares the goal's effect, clicks the other
    if len(matches) == 1:
        return {"choice": matches[0], "effect": want, "reason": "none"}
    if len(clicks) == 1 and want == "saves_quote":
        return {"choice": clicks[0], "effect": want, "reason": "none"}
    return {"choice": "abstain", "effect": "none", "reason": "ambiguous_controls"}


async def run(scenario, mode, variant, case, *, backend=None, faults=None, help_notes=True):
    data = {**DATA[case], **(faults or {})}
    backend = backend or MemoryBackend(data)
    session = Session(data, backend)

    @asynccontextmanager
    async def opened():
        yield session

    async def lookup(qid):
        return backend.by_id(qid)

    async def lookup_key(key):
        return backend.by_key(key)

    async def lookup_estimate(customer):
        return backend.estimate(customer)[1]

    class MockModel:
        """Provider-shaped stand-in: answers through the same Pick wire model a real adapter parses."""

        def __init__(self, name):
            self.name = name

        def with_structured_output(self, *args, **kwargs):
            return self

        async def ainvoke(self, messages):
            if data.get(self.name + "_error"):
                raise ConnectionError()
            payload = json.loads(messages[-1][1])
            wire = simulated_choice(payload["goal"], payload, data)
            raw = AIMessage(content=json.dumps(wire))
            return {"parsed": Pick.model_validate(wire), "raw": raw, "parsing_error": None}

    async def planner(goal, view, previous, calls, context=None):
        enabled = (
            ["gemini", "groq"]
            if not any(
                c["provider"] == "gemini" and c["outcome"] == "ConnectionError"
                for c in calls
            )
            else ["groq"]
        )
        return await decide(goal, view, previous, calls, MockModel, enabled, context)

    planner.wants_context = True

    return await journey(
        scenario,
        mode,
        variant,
        session_factory=opened,
        planner=planner,
        lookup=lookup,
        lookup_key=lookup_key,
        lookup_estimate=lookup_estimate,
        help_notes=help_notes,
    )
