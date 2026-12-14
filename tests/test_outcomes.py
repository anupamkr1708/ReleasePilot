"""P0-A: remediation, readiness and verification are separate typed observations."""
import asyncio
import json
import subprocess
import sys
import pytest
from releasepilot import browser, devops, ledger, opsclient, outcomes, workflow
from releasepilot.core import Observation, folder


def cli(*args):
    return subprocess.run(
        [sys.executable, "-m", "releasepilot.cli", *args], check=True, capture_output=True, text=True, timeout=60
    )


def report(rid):
    return json.loads((folder(rid) / "report.json").read_text())


def start_run(case):
    return asyncio.run(workflow.new("standard", case=case))["run"]


# ---- derivation table -------------------------------------------------------
@pytest.mark.parametrize(
    "approval,action,verification,expected",
    [
        ("approved", "succeeded", "passed", "succeeded"),
        ("approved", "succeeded", "failed", "failed"),
        ("approved", "succeeded", "inconclusive", "verification_inconclusive"),
        ("approved", "unconfirmed", "passed", "remediation_unconfirmed"),
        ("approved", "unconfirmed", "failed", "remediation_unconfirmed"),
        ("approved", "not_executed", "passed", "not_executed"),
        ("approved", "already_satisfied", "passed", "recovered_unattributed"),
        ("approved", "already_satisfied", "inconclusive", "verification_inconclusive"),
        ("rejected", None, None, "rejected"),
        ("pending", None, None, None),
    ],
)
def test_overall_outcome_is_derived_not_assigned(approval, action, verification, expected):
    assert outcomes.derive(approval, action, verification) == expected


def test_reply_lost_reconciliation_never_attributes_success():
    assert outcomes.action_outcome("already_running", reply_lost=True) == "unconfirmed"
    assert outcomes.action_outcome("already_running", prior="unconfirmed") == "unconfirmed"
    assert outcomes.action_outcome("already_running") == "already_satisfied"
    assert outcomes.action_outcome("started") == "succeeded"
    assert outcomes.action_outcome("target_changed") == "not_executed"


# ---- fixture flows through real fresh processes ---------------------------------
def test_verifier_timeout_preserves_action_result_and_a_fresh_process_resolves_it():
    rid = start_run("stopped_verify_timeout")
    original = report(rid)["incident"]
    cli("approve", rid)
    r = report(rid)
    assert r["remediation"]["outcome"] == "succeeded" and r["remediation"]["result"] == "started"
    assert r["recovery"] == "verification_inconclusive" and r["customer_health"] == "unknown"
    assert r["verification"]["classification"] == "inconclusive"
    assert ledger.get(rid)["dispatches"] == 1

    cli("verify", rid)  # verification-only, separate process
    r = report(rid)
    assert r["recovery"] == "succeeded" and r["customer_health"] == "healthy"
    assert [v["outcome"] for v in r["verifications"]] == ["inconclusive", "passed"]
    assert [v["kind"] for v in r["verifications"]] == ["post_remediation", "retry"]
    assert r["incident"] == original  # original incident is never overwritten
    assert ledger.get(rid)["dispatches"] == 1 and ledger.get(rid)["phase"] == "done"
    cli("verify", rid)  # safe to repeat
    assert len(report(rid)["verifications"]) == 3 and ledger.get(rid)["dispatches"] == 1


def test_confirmed_continuing_regression_is_failed_and_keeps_the_mismatch():
    rid = start_run("stopped_verify_regression")
    cli("approve", rid)
    r = report(rid)
    assert r["recovery"] == "failed" and r["remediation"]["outcome"] == "succeeded"
    assert r["verifications"][0]["outcome"] == "failed"
    seen = r["verifications"][0]["observed"]
    assert seen["displayed"] == 100 and seen["api"]["amount"] == 90  # observed mismatch retained


def test_lost_engine_reply_is_unconfirmed_and_later_health_is_not_attributed():
    rid = start_run("stopped_lost_reply")
    cli("approve", rid)
    r = report(rid)
    assert r["remediation"]["outcome"] == "unconfirmed" and r["remediation"]["reply_lost"]
    assert r["remediation"]["attributed"] is False
    assert r["verification"]["classification"] == "pass" and r["customer_health"] == "healthy"
    assert r["recovery"] == "remediation_unconfirmed"
    cli("verify", rid)
    assert report(rid)["recovery"] == "remediation_unconfirmed"  # health != cause
    assert ledger.get(rid)["dispatches"] == 1


def test_changed_target_records_not_executed_and_no_attribution():
    rid = start_run("stopped_target_changed")
    cli("approve", rid)
    r = report(rid)
    assert r["remediation"]["outcome"] == "not_executed" and r["remediation"]["attributed"] is False
    assert r["recovery"] == "not_executed"


def test_rejection_writes_nothing_and_presents_no_verification():
    rid = start_run("stopped")
    cli("reject", rid)
    r = report(rid)
    assert r["recovery"] == "rejected" and "verification" not in r and "remediation" not in r
    assert ledger.get(rid)["dispatches"] == 0 and ledger.get(rid)["phase"] == "pending"
    with pytest.raises(subprocess.CalledProcessError):
        cli("verify", rid)  # nothing was approved, so nothing to verify


def test_verify_refuses_before_approval_and_never_writes():
    rid = start_run("stopped")
    with pytest.raises(subprocess.CalledProcessError):
        cli("verify", rid)
    assert ledger.get(rid)["decision"] is None and ledger.get(rid)["dispatches"] == 0


def test_repeated_approval_does_not_repeat_remediation():
    rid = start_run("stopped")
    cli("approve", rid)
    cli("approve", rid)
    assert ledger.get(rid)["dispatches"] == 1 and report(rid)["recovery"] == "succeeded"


# ---- live-origin wiring with the REAL broker logic and ledger -------------------
CID = "d" * 64


class FakeEngine:
    def __init__(self, lose_reply=False, swap_id=None):
        self.state, self.starts, self.lose_reply, self.swap_id = "exited", [], lose_reply, swap_id

    def inspect(self):
        return {"id": self.swap_id or CID, "state": self.state, "finished": "t0", "oom": False,
                "operator_stop": True, "project": "releasepilot", "service": "backend"}

    def start(self, cid):
        self.starts.append(cid)
        self.state = "running"
        if self.lose_reply:
            raise ConnectionError("reply lost after the command ran")


def qa(classification, **observed):
    obs = Observation(**observed).model_dump()
    return {"classification": classification, "reason": classification, "reason_code": "x", "observed": obs,
            "expected_inr": 100, "steps": [], "model_calls": [], "choices": [], "views": [], "elapsed_s": 0.1}


@pytest.fixture
def live(monkeypatch):
    engine = FakeEngine()
    journeys = []  # scripted results, consumed in order

    async def fake_journey(scenario, mode, variant, **kw):
        item = journeys.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def rpc(name, args=None):
        if name == "start_approved_target_service":
            # Real broker logic: ledger claim, identity/precondition checks, one write.
            return {"result": devops.start(args["run_id"], engine.inspect, engine.start)}
        if name == "inspect_target_service":
            return engine.inspect()
        if name == "get_target_logs":
            return {"events": []}
        return {"path": "target-app/frontend/price.js", "seed_matches": True, "constant_line": 2}

    async def health():
        return {"status": 502, "ready": False}

    async def served():
        return {"sha256": "x"}

    async def ready():
        return True

    monkeypatch.setattr(browser, "journey", fake_journey)
    monkeypatch.setattr(opsclient, "rpc", rpc)
    monkeypatch.setattr(opsclient, "health", health)
    monkeypatch.setattr(opsclient, "served_display", served)
    monkeypatch.setattr(opsclient, "readiness", ready)
    outage = qa("failed_request", customer="standard", http=502, network_status=502, kind="quote")
    healthy = qa("pass", customer="standard", http=200, network_status=200, kind="quote")
    return engine, journeys, outage, healthy


def test_live_broker_start_then_verifier_timeout_then_retry_keeps_one_start(live):
    engine, journeys, outage, healthy = live
    journeys += [outage, qa("inconclusive") | {"reason": "TimeoutError"}, healthy]
    d = asyncio.run(workflow.new("standard"))
    assert d["origin"] == "live" and d["approval"] == "pending"
    d = asyncio.run(workflow.invoke(d["run"], None, "approved"))
    assert engine.starts == [CID]
    assert d["remediation"]["result"] == "started" and d["remediation"]["readiness"] == "ready"
    assert d["recovery"] == "verification_inconclusive"
    d = asyncio.run(workflow.reverify(d["run"]))  # new saver connection, no approval, no engine write
    assert d["recovery"] == "succeeded" and d["verification"]["classification"] == "pass"
    assert engine.starts == [CID] and ledger.get(d["run"])["dispatches"] == 1
    assert d["incident"]["classification"] == "service_unavailable"
    assert d["timings"]["verification_elapsed_s"] > 0 and "operator_wait_s" in d["timings"]


def test_live_verifier_exception_is_inconclusive_not_failed(live):
    engine, journeys, outage, healthy = live
    journeys += [outage, RuntimeError("browser died"), healthy]
    rid = asyncio.run(workflow.new("standard"))["run"]
    d = asyncio.run(workflow.invoke(rid, None, "approved"))
    assert d["recovery"] == "verification_inconclusive"
    assert d["verification"]["reason"] == "RuntimeError" and d["remediation"]["outcome"] == "succeeded"


def test_live_continuing_regression_after_successful_start_is_failed(live):
    engine, journeys, outage, healthy = live
    journeys += [outage, qa("failed_request", customer="standard", http=503, network_status=503, kind="quote")]
    rid = asyncio.run(workflow.new("standard"))["run"]
    d = asyncio.run(workflow.invoke(rid, None, "approved"))
    assert d["recovery"] == "failed" and d["verification"]["observed"]["http"] == 503


def test_live_lost_reply_after_command_ran_is_unconfirmed(live):
    engine, journeys, outage, healthy = live
    engine.lose_reply = True
    journeys += [outage, healthy]
    rid = asyncio.run(workflow.new("standard"))["run"]
    d = asyncio.run(workflow.invoke(rid, None, "approved"))
    # The command ran once. The reconciling look sees 'running' but cannot show who started it.
    assert engine.starts == [CID] and d["remediation"]["reply_lost"] is True
    assert d["remediation"]["outcome"] == "unconfirmed" and d["recovery"] == "remediation_unconfirmed"
    assert d["customer_health"] == "healthy" and d["remediation"]["attributed"] is False


def test_live_changed_target_identity_does_not_execute(live):
    engine, journeys, outage, healthy = live
    journeys += [outage, healthy]
    rid = asyncio.run(workflow.new("standard"))["run"]
    engine.swap_id = "e" * 64  # container replaced between diagnosis and approval
    d = asyncio.run(workflow.invoke(rid, None, "approved"))
    assert engine.starts == [] and d["remediation"]["outcome"] == "not_executed"
    assert d["recovery"] == "not_executed"


def test_live_process_death_after_the_claim_reconciles_read_only_and_never_redispatches(live):
    """1.3 P0.3: the claim is committed, the process dies before the engine call. A fresh process must
    look, not write: the target is still stopped, so what ran cannot be established."""
    engine, journeys, outage, healthy = live
    journeys += [outage, healthy]
    d = asyncio.run(workflow.new("standard"))
    rid = d["run"]
    ledger.decide(rid, "approved")
    assert ledger.claim(rid, ledger.get(rid)["proposal"]) == "execute"  # ...and the process dies here
    d = asyncio.run(workflow.invoke(rid, None, "approved"))
    assert engine.starts == [], "no engine write from the recovering process"
    assert d["remediation"]["result"] == "unconfirmed_previous_attempt" and d["remediation"]["outcome"] == "unconfirmed"
    assert d["recovery"] == "remediation_unconfirmed" and d["remediation"]["attributed"] is False
    assert ledger.get(rid)["dispatches"] == 1
