"""1.3 P0.3: boundary regressions that the 1.2 suite did not pin down.

Audit of the rest of the P0.3 list (already covered, with the test that covers it):
  lost response after persistence ........ test_submission.py::test_commit_with_lost_reply_is_reconciled_to_exactly_one_quote
  conflicting key payload ................ test_idempotency.py::test_key_reuse_with_different_data_conflicts_without_disclosure
  concurrent submissions (one key) ....... test_idempotency.py::test_concurrent_requests_with_one_key_create_one_quote
  stale browser references ............... test_submission.py::test_stale_reference_is_pre_dispatch_and_never_counts_as_a_write
  invalid / expired / changed approval ... test_recovery.py::test_expired_wrong_run_rejected_changed_intent
  changed target ......................... test_outcomes.py::test_changed_target_records_not_executed_and_no_attribution
  broker reply loss ...................... test_outcomes.py::test_live_lost_reply_after_command_ran_is_unconfirmed
  uncertain verification ................. test_outcomes.py::test_verifier_timeout_preserves_action_result_and_a_fresh_process_resolves_it
  stale reports .......................... test_release_13_verify.py (1.3)
Added below: success shown without persisted evidence, truly concurrent approvals in two processes,
and a process that died between the dispatch claim and its acknowledgement.
"""
import asyncio
import json
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

from releasepilot import ledger, replay, workflow
from releasepilot.core import ROOT, folder
from .helpers import AppBackend, count_quotes, load_app


class PhantomBackend(AppBackend):
    """The page shows a receipt, but nothing was persisted (a fabricated or optimistic UI)."""

    def post(self, customer, key):
        return 200, {"id": "a" * 32, "customer": customer, "amount": {"standard": 100, "member": 90}[customer]}

    def by_key(self, key):
        return None

    def by_id(self, quote_id):
        return {"detail": "quote_not_found"}


@pytest.mark.parametrize("mode", ["baseline", "agent"])
def test_a_visible_receipt_without_persisted_evidence_is_never_a_pass(tmp_path, mode):
    db = tmp_path / "phantom.sqlite"
    with TestClient(load_app(db).app) as client:
        q = asyncio.run(replay.run("standard", mode, "default", "clean", backend=PhantomBackend(client)))
    assert q["classification"] != "pass", q["classification"]
    assert count_quotes(db) == 0 and q["observed"]["persisted"] != "present"


def cli(*args):
    return subprocess.run([sys.executable, "-m", "releasepilot.cli", *args], capture_output=True, text=True, timeout=90, cwd=ROOT)


def test_concurrent_approvals_in_two_processes_dispatch_exactly_once():
    rid = asyncio.run(workflow.new("standard", case="stopped_verify_timeout"))["run"]
    procs = [subprocess.Popen([sys.executable, "-m", "releasepilot.cli", "approve", rid], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT) for _ in range(2)]
    codes = [p.wait(timeout=90) for p in procs]
    assert 0 in codes, "at least one approval must complete (the other may be refused while the run is locked)"
    assert ledger.get(rid)["dispatches"] == 1
    assert cli("approve", rid).returncode == 0  # a later repeat is a no-op
    assert ledger.get(rid)["dispatches"] == 1
    assert json.loads((folder(rid) / "report.json").read_text())["remediation"]["outcome"] == "succeeded"


def test_a_process_that_died_between_claim_and_acknowledgement_is_never_re_dispatched():
    rid = asyncio.run(workflow.new("standard", case="stopped_verify_timeout"))["run"]
    row = ledger.get(rid)
    ledger.decide(rid, "approved")
    assert ledger.claim(rid, row["proposal"]) == "execute"  # the claim is committed; the process "dies" here
    assert cli("approve", rid).returncode == 0  # a fresh process resumes
    r = json.loads((folder(rid) / "report.json").read_text())
    assert ledger.get(rid)["dispatches"] == 1, "the claim counts the dispatch; recovery reconciles read-only"
    assert r["remediation"]["outcome"] == "unconfirmed" and r["recovery"] == "remediation_unconfirmed"
    # unknown causality stays unknown, even after a later healthy verification
    assert cli("verify", rid, "--verifier", "baseline").returncode == 0
    r = json.loads((folder(rid) / "report.json").read_text())
    assert r["remediation"]["outcome"] == "unconfirmed" and ledger.get(rid)["dispatches"] == 1
    assert r["recovery"] == "remediation_unconfirmed" and r["customer_health"] in ("healthy", "unknown")
