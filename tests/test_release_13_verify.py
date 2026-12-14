"""1.3 P0.2: one eligibility path for `verify`, `verify --check` and the acceptance script.

The 1.2 field failure: the operator passed a successful, never-remediated assisted run to
`verify-append`. The script indexed summary.verification_attempts directly (KeyError), carried on
after the engine's refusal and snapshotted a failed attempt. These tests reproduce that shape with
replayed runs (no browser, no broker) and prove the new checks would have caught it.
"""
import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys

import pytest

from releasepilot import eligibility as el
from releasepilot import ledger, opsclient, replay, workflow
from releasepilot.core import ROOT, folder, home

RID = "11111111-1111-4111-8111-111111111111"


def cli(*args):
    return subprocess.run([sys.executable, "-m", "releasepilot.cli", *args], capture_output=True, text=True, timeout=90, cwd=ROOT)


def new(scenario="standard", case="stopped_verify_timeout", **kw):
    return asyncio.run(workflow.new(scenario, case=case, **kw))["run"]



def approved(case="stopped_verify_timeout"):
    rid = new(case=case)
    cli("approve", rid)
    return rid


def state_fingerprint(rid):
    """Everything a refused verification must leave exactly as it found it."""
    out = {}
    for p in sorted(folder(rid).rglob("*")):
        if p.is_file():
            out[str(p.relative_to(home()))] = hashlib.sha256(p.read_bytes()).hexdigest()
    try:
        out["ledger"] = ledger.get(rid)
    except ValueError:
        out["ledger"] = None
    db = sqlite3.connect(home() / "checkpoints.sqlite")
    try:
        out["checkpoints"] = db.execute("SELECT COUNT(*) FROM checkpoints WHERE thread_id=?", (rid,)).fetchone()[0]
    finally:
        db.close()
    return out


# ---- pure rule table: every refusal names its code, nothing is read as permission ----------
def base(**over):
    v = {
        "run": RID, "scenario": "standard", "mode": "assisted", "origin": "live", "approval": "approved",
        "report_schema": 2, "remediation": {"result": "started", "outcome": "succeeded"},
        "verifications": [{"attempt": 1, "classification": "pass"}], "verification": {"classification": "pass"},
    }
    return {**v, **over}


def rec(**over):
    return {"decision": "approved", "dispatches": 1, "decided_at": "2026-12-13T00:00:00+00:00", **over}


def doc(**over):
    return {"run": RID, "approval": "approved", "verifications": [{"attempt": 1}], "action_record": {"dispatches": 1}, **over}


def judge(values=None, pending=False, record="default", report="default", err=None):
    return el.evaluate(
        RID, base() if values is None else values, pending, rec() if record == "default" else record,
        doc() if report == "default" else report, err,
    )


def test_a_complete_approved_run_is_eligible_and_an_already_passed_one_is_a_legitimate_retry():
    r = judge()
    assert r.eligible and r.facts["attempts"] == 1 and r.facts["already_passed"] and "already passed" in r.reason
    assert judge(values=base(verifications=[{"attempt": 1, "classification": "inconclusive"}])).facts["already_passed"] is False


@pytest.mark.parametrize(
    "kwargs, code",
    [
        (dict(values={}), el.UNKNOWN_RUN),
        (dict(values=base(run="22222222-2222-4222-8222-222222222222")), el.IDENTITY_MISMATCH),
        (dict(values=base(mode=None)), el.STATE_MALFORMED),
        (dict(values=base(scenario=7)), el.STATE_MALFORMED),
        (dict(values=base(approval="pending")), el.APPROVAL_PENDING),
        (dict(pending=True), el.APPROVAL_PENDING),
        (dict(values=base(approval="rejected")), el.APPROVAL_REJECTED),
        (dict(values=base(approval="not_requested")), el.NOT_APPROVED),
        (dict(values=base(approval=None)), el.NOT_APPROVED),
        (dict(values={k: v for k, v in base().items() if k != "remediation"}), el.NO_REMEDIATION),
        (dict(values=base(remediation={})), el.NO_REMEDIATION),
        (dict(values=base(remediation={"outcome": "succeeded"})), el.STATE_MALFORMED),
        (dict(record=None), el.LEDGER_MISMATCH),
        (dict(record=rec(decision="rejected")), el.LEDGER_MISMATCH),
        (dict(record=rec(decision=None)), el.LEDGER_MISMATCH),
        (dict(record=rec(dispatches=2)), el.DISPATCH_ANOMALY),
        (dict(values=base(report_schema="2")), el.STATE_MALFORMED),
        (dict(values=base(verifications=[{"attempt": 2}])), el.HISTORY_MALFORMED),
        (dict(values=base(verifications=["x"])), el.HISTORY_MALFORMED),
        (dict(values=base(verifications=None)), el.HISTORY_MALFORMED),  # a verification without history is not trusted
        (dict(report=None, err="missing"), el.REPORT_MISSING),
        (dict(report=None, err="malformed"), el.REPORT_MALFORMED),
        (dict(report=doc(run="22222222-2222-4222-8222-222222222222")), el.IDENTITY_MISMATCH),
        (dict(report=doc(approval="pending")), el.REPORT_STALE),
        (dict(report=doc(verifications=[])), el.REPORT_STALE),
        (dict(report=doc(action_record={"dispatches": 0})), el.REPORT_STALE),
    ],
)
def test_every_refusal_has_a_typed_code_and_a_next_step(kwargs, code):
    r = judge(**kwargs)
    assert not r.eligible and r.code == code, r
    assert r.reason and r.next, "a refusal must say why and what to do"


def test_legacy_1_0_reports_are_accepted_through_the_migration_policy_not_by_missing_fields():
    legacy = base()
    for k in ("report_schema", "verifications"):
        legacy.pop(k)
    legacy["verification"] = {"classification": "pass"}
    r = judge(values=legacy, record=rec(dispatches=None), report=doc(verifications=None, verification={"classification": "pass"}, action_record=None))
    assert r.eligible and r.facts["legacy"] and r.facts["attempts"] == 1 and r.facts["dispatches"] is None
    # a legacy run with no verification at all is attempt zero, still decided by the same rules
    none = {k: v for k, v in legacy.items() if k != "verification"}
    assert judge(values=none, record=rec(dispatches=None), report=doc(verifications=None, action_record=None)).facts["attempts"] == 0
    # ...but legacy tolerance never turns a missing approval or ledger row into permission
    assert not judge(values={**legacy, "approval": None}).eligible
    assert judge(values=legacy, record=None).code == el.LEDGER_MISMATCH


# ---- real runs, real CLI: exit codes, output and zero side effects ---------------------------
def clean_run():  # the 1.2 mistake: a successful run with no incident and no remediation
    return new(case="clean")


def test_the_1_2_mistake_a_clean_successful_run_is_refused_with_exit_4_no_traceback_and_no_writes():
    rid = clean_run()
    before = state_fingerprint(rid)
    for args in (("verify", rid), ("verify", rid, "--verifier", "baseline")):
        p = cli(*args)
        assert p.returncode == el.EXIT_INELIGIBLE == 4
        assert "verify refused (not_approved)" in p.stderr and "next:" in p.stderr
        assert "Traceback" not in p.stderr + p.stdout and "KeyError" not in p.stderr
    c = cli("verify", rid, "--check")
    assert c.returncode == 4 and json.loads(c.stdout)["code"] == "not_approved"
    assert state_fingerprint(rid) == before


@pytest.mark.parametrize("which, code", [("pending", "approval_pending"), ("rejected", "approval_rejected")])
def test_pending_and_rejected_runs_are_refused_without_touching_state(which, code):
    rid = new(scenario="member", case="bug")
    if which == "rejected":
        cli("reject", rid)
    before = state_fingerprint(rid)
    p = cli("verify", rid, "--verifier", "baseline")
    assert p.returncode == 4 and f"({code})" in p.stderr
    assert state_fingerprint(rid) == before


def test_unknown_and_malformed_ids_are_refused_with_typed_codes():
    new(case="clean")  # make sure a state directory exists
    unknown = cli("verify", RID, "--check")
    assert unknown.returncode == 4 and json.loads(unknown.stdout)["code"] == "unknown_run"
    for bad in ("not-a-uuid", "../../etc/passwd", "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"):
        p = cli("verify", bad)
        assert p.returncode == 4 and "malformed_run_id" in p.stderr and "Traceback" not in p.stderr


def test_a_refused_verification_never_reaches_the_browser_or_the_broker(monkeypatch):
    from releasepilot import browser

    def boom(*a, **k):
        raise AssertionError("must not be called for an ineligible run")

    rid = clean_run()
    monkeypatch.setattr(browser, "journey", boom)
    monkeypatch.setattr(opsclient, "rpc", boom)
    monkeypatch.setattr(replay, "run", boom)
    with pytest.raises(el.Ineligible) as err:
        asyncio.run(workflow.reverify(rid, "baseline"))
    assert err.value.result.code == "not_approved" and isinstance(err.value, ValueError)


def test_an_approved_run_stays_eligible_and_a_retry_appends_exactly_one_attempt_with_the_same_dispatch_count():
    rid = approved()
    c1 = json.loads(cli("verify", rid, "--check").stdout)
    assert c1["eligible"] and c1["facts"]["attempts"] == 1 and c1["facts"]["dispatches"] == 1
    p = cli("verify", rid, "--verifier", "baseline")
    assert p.returncode == 0, p.stderr
    c2 = json.loads(cli("verify", rid, "--check").stdout)
    assert c2["facts"]["attempts"] == 2 and c2["facts"]["dispatches"] == 1
    for key in ("approval", "decided_at", "remediation_result"):
        assert c1["facts"][key] == c2["facts"][key]
    # a run that has now passed can be verified again (a legitimate verification-only retry)
    assert c2["facts"]["already_passed"] and cli("verify", rid, "--verifier", "baseline").returncode == 0
    assert ledger.get(rid)["dispatches"] == 1


# ---- tampered or stale durable records: never read as permission -----------------------------
def test_missing_malformed_and_stale_reports_are_refused_and_resume_repairs_them():
    rid = approved()
    path = folder(rid) / "report.json"
    good = path.read_bytes()
    cli("verify", rid, "--verifier", "baseline")  # advance durable state to 2 attempts
    path.write_bytes(good)  # the report now lags the durable state: a stale report
    p = cli("verify", rid, "--verifier", "baseline")
    assert p.returncode == 4 and "report_stale" in p.stderr
    path.write_text("{ not json")
    assert "report_malformed" in cli("verify", rid, "--check").stdout
    path.unlink()
    assert "report_missing" in cli("verify", rid, "--check").stdout
    assert cli("resume", rid).returncode == 0  # rewrites the report from durable state, as the refusal advises
    assert json.loads(cli("verify", rid, "--check").stdout)["eligible"]


def test_ledger_tampering_is_refused(tmp_path):
    rid = approved()
    db = home() / "approvals.sqlite"
    with sqlite3.connect(db) as c:
        c.execute("UPDATE actions SET dispatches=2 WHERE run=?", (rid,))
    p = cli("verify", rid, "--verifier", "baseline")
    assert p.returncode == 4 and "dispatch_anomaly" in p.stderr
    with sqlite3.connect(db) as c:
        c.execute("UPDATE actions SET dispatches=1, decision='rejected' WHERE run=?", (rid,))
    assert "ledger_mismatch" in cli("verify", rid, "--check").stdout
    with sqlite3.connect(db) as c:
        c.execute("DELETE FROM actions WHERE run=?", (rid,))
    assert "ledger_mismatch" in cli("verify", rid, "--check").stdout


def test_the_check_is_read_only_and_never_creates_a_ledger():
    rid = clean_run()
    (home() / "approvals.sqlite").unlink(missing_ok=True)
    cli("verify", rid, "--check")
    assert not (home() / "approvals.sqlite").exists()


# ---- the acceptance helper and the real shell wrapper ---------------------------------------
def chk(*args):
    return subprocess.run([sys.executable, "scripts/acceptance_lib.py", *args], capture_output=True, text=True, timeout=90, cwd=ROOT)


def test_acceptance_helper_shares_the_product_decision_and_gives_concise_exit_2():
    rid = clean_run()
    p = chk("verify-eligible", rid)
    assert p.returncode == 2 and "not_approved" in p.stderr and "next:" in p.stderr and "Traceback" not in p.stderr
    ok = approved()
    q = chk("verify-eligible", ok)
    assert q.returncode == 0 and "eligible" in q.stdout
    assert chk("verify-eligible", "../x").returncode == 2


def test_acceptance_snapshot_fails_closed_instead_of_saving_nothing(tmp_path):
    p = chk("snapshot", RID, str(tmp_path / "out"))
    assert p.returncode == 1 and "no report" in p.stderr and not (tmp_path / "out").exists()
    assert chk("snapshot", "../..", str(tmp_path / "o2")).returncode == 2


def test_acceptance_compare_catches_a_changed_action_record_and_a_wrong_attempt_count(tmp_path):
    rid = approved()
    before = tmp_path / "b.json"
    assert chk("verify-eligible", rid, "--save", str(before)).returncode == 0
    assert oct(before.stat().st_mode & 0o777) == "0o600"
    # no verification happened: attempts did not increase, so compare must fail
    p = chk("verify-compare", rid, str(before))
    assert p.returncode == 1 and "expected +1" in p.stderr
    cli("verify", rid, "--verifier", "baseline")
    assert chk("verify-compare", rid, str(before)).returncode == 0
    # failure injection: a retry that re-dispatched would be caught
    facts = json.loads(before.read_text()) | {"dispatches": 0}
    before.write_text(json.dumps(facts))
    q = chk("verify-compare", rid, str(before))
    assert q.returncode == 1 and "dispatches changed" in q.stderr


WRAPPER_ENV = {"RP_PY": sys.executable}


def wrapper(rid):
    return subprocess.run(
        ["bash", "scripts/wsl_acceptance.sh", "verify-append", rid], capture_output=True, text=True, timeout=120,
        cwd=ROOT, env={**os.environ, **WRAPPER_ENV},
    )


def test_real_wrapper_refuses_the_1_2_mistake_with_nonzero_exit_and_leaves_no_snapshot_or_traceback():
    rid = clean_run()
    before = state_fingerprint(rid)
    p = wrapper(rid)
    assert p.returncode == 2, p.stdout + p.stderr
    assert "not_approved" in p.stderr and "STOPPED" in p.stderr
    assert "Traceback" not in p.stderr + p.stdout and "KeyError" not in p.stderr + p.stdout
    assert not (ROOT / ".rp" / "acceptance" / rid).exists() and not (home() / "acceptance" / rid).exists()
    assert state_fingerprint(rid) == before


@pytest.mark.parametrize("bad", ["../../tmp/x", "abc", RID])
def test_real_wrapper_rejects_malformed_and_unknown_ids_before_creating_any_path(bad):
    # A working checkout can already contain legitimate acceptance
    # evidence from earlier live runs. A refusal must preserve it.
    def acceptance_fingerprint(directory):
        if not directory.exists():
            return None

        entries = {}

        for item in sorted(directory.rglob("*")):
            relative = str(item.relative_to(directory))

            if item.is_symlink():
                entries[relative] = ("symlink", os.readlink(item))
            elif item.is_dir():
                entries[relative] = ("directory",)
            elif item.is_file():
                entries[relative] = (
                    "file",
                    hashlib.sha256(item.read_bytes()).hexdigest(),
                )
            else:
                entries[relative] = ("other",)

        return entries

    directories = {
        ROOT / ".rp" / "acceptance",
        home() / "acceptance",
    }

    before = {
        directory: acceptance_fingerprint(directory)
        for directory in directories
    }

    p = wrapper(bad)

    assert p.returncode == 2, p.stdout + p.stderr
    assert "Traceback" not in p.stderr + p.stdout

    after = {
        directory: acceptance_fingerprint(directory)
        for directory in directories
    }

    assert after == before, (
        "A refused verification changed acceptance evidence"
    )


def test_wrapper_script_has_no_unchecked_direct_report_indexing_left():
    text = (ROOT / "scripts/wsl_acceptance.sh").read_text()
    stage = text[text.index("\nverify-append)\n"):text.index("\nrecovery)\n")]
    assert 'json.load(open(sys.argv[1]))["summary"]' not in text  # the 1.2 KeyError source
    assert "must chk verify-eligible" in stage and "must chk verify-compare" in stage and "must chk snapshot" in stage
    assert stage.index("must chk verify-eligible") < stage.index("\n  qa verify ") < stage.index("must chk snapshot")
    assert 'exit "$rc"' in stage  # the verify exit status is propagated even though the script runs without errexit
    assert text.count("set -uo pipefail") == 1  # errexit stays off by design; propagation is explicit


# ---- 1.3 P1.4: operator clarity without leaking references, transcripts or secrets -------------------
def test_summary_names_the_path_reason_dispatches_and_the_next_valid_command():
    rid = new(scenario="member", case="bug")
    s = json.loads(cli("show", rid, "--summary").stdout)
    assert s["selected_path"].startswith("baseline") and s["terminal_reason"] and s["proposal_eligible"] is True
    assert s["initial_regression"] == "functional_regression" and s["approval"] == "pending"
    assert s["next_command"].startswith(f"bash scripts/qa approve {rid}") and s["evidence"].endswith(f"{rid}/report.json")
    cli("approve", rid)
    s = json.loads(cli("show", rid, "--summary").stdout)
    assert s["dispatches"] == 1 and s["recovery"] in ("succeeded", "verification_inconclusive")
    text = cli("show", rid, "--summary", "--text").stdout
    assert f"run        {rid}" in text and "dispatches 1" in text and "evidence" in text


def test_inconclusive_recovery_points_at_the_verification_only_command():
    rid = approved()
    s = json.loads(cli("show", rid, "--summary").stdout)
    assert s["recovery"] == "verification_inconclusive"
    assert s["next_command"] == f"bash scripts/qa verify {rid} --verifier baseline   # verification only: no approval, no engine call"


def test_summary_text_and_json_never_carry_element_references_keys_or_hidden_reasoning():
    rid = approved()
    out = cli("show", rid, "--summary").stdout + cli("show", rid, "--summary", "--text").stdout
    for forbidden in ('"ref"', "[ref=", "GEMINI", "GROQ", "api_key", "Idempotency-Key", "reasoning", "traceback"):
        assert forbidden.lower() not in out.lower()


def test_legacy_1_0_reports_still_render_with_the_new_fields_absent_not_invented():
    from releasepilot import render

    legacy = {"run": RID, "origin": "live", "mode": "baseline", "approval": "approved", "recovery": "failed",
              "qa": {"classification": "functional_regression", "reason": "x"}, "remediation": {"result": "applied"},
              "verification": {"classification": "inconclusive"}}
    s = render.run_summary(legacy)
    assert s["recovery_semantics"] == "legacy_1.0" and s["dispatches"] is None and s["terminal_reason"] is None
    assert "run" in "\n".join(render.run_lines(s)) and s["next_command"] is None
