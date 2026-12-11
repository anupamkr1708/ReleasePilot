"""P0-B at the journey boundary. The fake browser posts to the REAL app + SQLite."""
import asyncio
import json
import pytest
from fastapi.testclient import TestClient
from releasepilot import replay
from releasepilot.core import Action
from .helpers import AppBackend, count_quotes, load_app

BOTH = pytest.mark.parametrize("mode", ["baseline", "agent"])


def run(env, scenario, mode, case, variant="default", faults=None):
    _, backend, _ = env
    return asyncio.run(replay.run(scenario, mode, variant, case, backend=backend, faults=faults))


@BOTH
def test_commit_with_lost_reply_is_reconciled_to_exactly_one_quote(env, mode):
    q = run(env, "standard", mode, "lost_reply")
    assert q["classification"] == "pass", q["reason"]
    assert count_quotes(env[2]) == 1
    # The refreshed snapshot already showed the receipt: observation reconciled it, no second click.
    assert [e["event"] for e in q["events"]] == ["dispatch_uncertain"]
    assert q["submission"]["dispatches"] == 1 and q["observed"]["posts_observed"] == 1
    assert q["observed"]["keyed"]["id"] == q["observed"]["quote_id"]
    assert env[0].get("/api/requests/" + q["request_key"]).json()["presentations"] == 1


@BOTH
def test_lost_reply_and_no_visible_receipt_reuses_the_key_then_reports_write_confirmed(env, mode):
    q = run(env, "standard", mode, "receipt_missing", faults={"lose_reply": True})
    assert q["classification"] == "inconclusive"
    assert q["terminal"]["code"] == "submission_persisted_unverified"
    assert q["events"][0]["event"] == "dispatch_uncertain"
    assert {e["persisted"] for e in q["events"] if e["event"] == "reconcile"} == {"present"}
    # Every extra click replayed the same key: one quote, presented several times.
    assert count_quotes(env[2]) == 1
    assert env[0].get("/api/requests/" + q["request_key"]).json()["presentations"] == q["submission"]["dispatches"]


@BOTH
def test_tool_error_after_commit_does_not_double_submit(env, mode):
    q = run(env, "standard", mode, "clean", faults={"tool_error_after_commit": True})
    assert q["classification"] == "pass" and count_quotes(env[2]) == 1


@BOTH
def test_no_commit_and_lost_reply_completes_once(env, mode):
    q = run(env, "standard", mode, "lost_commit")
    assert q["classification"] == "pass" and count_quotes(env[2]) == 1
    assert q["events"][1] == {"event": "reconcile", "persisted": "absent"}
    assert q["submission"]["dispatches"] == 2  # one lost, one safe retry, same key


@BOTH
def test_unreconcilable_submission_is_inconclusive_and_not_retried(env, mode):
    env[1].lookups_fail = True
    q = run(env, "standard", mode, "lost_commit")
    assert q["classification"] == "inconclusive"
    assert q["terminal"]["code"] == "submission_unknown"
    assert q["submission"]["dispatches"] == 1 and count_quotes(env[2]) == 0
    assert {"event": "key_lookup_failed", "error": "ConnectionError"} in q["events"]  # the cause is visible


@BOTH
def test_quote_exists_but_receipt_missing_is_not_a_pass_or_incident(env, mode):
    q = run(env, "standard", mode, "receipt_missing")
    assert q["classification"] == "inconclusive"
    assert q["terminal"]["code"] == "submission_persisted_unverified"
    assert q["observed"]["persisted"] == "present" and q["observed"]["displayed"] is None
    assert "Write confirmed" in q["reason"] and count_quotes(env[2]) == 1
    assert q["classification"] not in ("functional_regression", "failed_request")  # no incident


@BOTH
def test_receipt_for_another_customer_is_not_a_pass_or_incident(env, mode):
    # Server stored a member quote; the page rendered a receipt for a standard customer.
    q = run(env, "member", mode, "bug", faults={"show_customer": "standard", "display": 100})
    assert q["classification"] == "inconclusive"
    assert q["terminal"]["code"] == "wrong_customer"
    assert q["classification"] not in ("functional_regression", "failed_request")


def test_distinct_requests_get_distinct_keys_and_quotes(env):
    a = run(env, "standard", "baseline", "clean")
    b = run(env, "standard", "baseline", "clean")
    assert a["request_key"] != b["request_key"]
    assert a["observed"]["quote_id"] != b["observed"]["quote_id"]
    assert count_quotes(env[2]) == 2 and a["classification"] == b["classification"] == "pass"


def test_old_receipt_cannot_make_a_new_journey_healthy(env):
    """A receipt naming a quote that is not bound to THIS journey's key is rejected."""
    first = run(env, "standard", "baseline", "clean")
    stale_id = first["observed"]["quote_id"]
    _, backend, _ = env
    original = backend.post

    def stale(customer, key):
        status, quote = original(customer, key)
        return status, {**quote, "id": stale_id}  # receipt shows an OLD quote id

    backend.post = stale
    q = asyncio.run(replay.run("standard", "baseline", "default", "clean", backend=backend))
    assert q["classification"] == "inconclusive" and q["terminal"]["code"] == "evidence_mismatch"


def test_stale_reference_is_pre_dispatch_and_never_counts_as_a_write(env):
    from releasepilot import browser

    calls = {"n": 0}

    async def planner(goal, view, previous, calls_):
        calls["n"] += 1
        btn = next(r for r, c in view["controls"].items() if c["role"] == "button")
        box = next(r for r, c in view["controls"].items() if c["role"] == "combobox")
        if view["selected"] != "standard":
            return Action(kind="select", ref=box, value="standard")
        if calls["n"] == 2:
            return Action(kind="click", ref="e999")  # stale: rejected before any tool call
        return Action(kind="click", ref=btn)

    _, backend, _ = env
    q = asyncio.run(
        replay.journey("standard", "agent", "default",
                       session_factory=lambda: replay.asynccontextmanager(_opened(backend, "clean"))(),
                       planner=planner, lookup=lambda i: _a(backend.by_id(i)),
                       lookup_key=lambda k: _a(backend.by_key(k)), lookup_estimate=lambda c: _a(backend.estimate(c)[1])))
    assert q["classification"] == "pass" and q["submission"]["dispatches"] == 1
    assert not q["events"] or all(e["event"] != "dispatch_uncertain" for e in q["events"])
    assert q["steps"].count({"tool": "browser_click", "outcome": "ok"}) == 1


async def _a(x):
    return x


def _opened(backend, case):
    session = replay.Session({**replay.DATA[case]}, backend)

    async def opened():
        yield session

    return opened


def test_conflicting_key_reuse_is_not_an_application_incident(env):
    """If a journey changes customer after submitting, the 409 is its own doing."""
    from releasepilot.core import CONTRACT, Observation, assess

    obs = Observation(customer="member", http=409, network_status=409, kind="quote")
    a = assess(CONTRACT["journeys"]["member"], obs)
    assert a.verdict == "inconclusive" and a.code.value == "wrong_business_action"


@BOTH
def test_baseline_and_agent_share_the_same_side_effect_protection(env, mode):
    q = run(env, "standard", mode, "outcome_unknown")  # frontend shows 'Request outcome unknown'
    assert q["classification"] == "pass" and count_quotes(env[2]) == 1
    assert any(e["event"] == "reconcile" and e["persisted"] == "present" for e in q["events"])
    assert q["submission"]["dispatches"] == 2


def test_submission_cap_bounds_repeated_clicking(env):
    q = run(env, "standard", "baseline", "clean", faults={"receipt_missing": True})
    assert q["submission"]["dispatches"] <= 3 and count_quotes(env[2]) == 1


def test_an_older_backend_without_key_lookup_is_diagnosable_not_a_silent_failure(env):
    from releasepilot import browser

    class Old:  # a 1.0 image answers an unknown path with the default 404 body
        def __init__(self, backend):
            self.b = backend

        def __getattr__(self, name):
            return getattr(self.b, name)

        def by_key(self, key):
            raise browser.EvidenceError("request_lookup_unsupported", browser.Reason.EVIDENCE_MISSING)

    q = asyncio.run(replay.run("standard", "baseline", "default", "clean", backend=Old(env[1])))
    assert q["classification"] == "inconclusive" and q["terminal"]["code"] == "evidence_missing"
    assert {"event": "key_lookup_failed", "error": "request_lookup_unsupported"} in q["events"]
