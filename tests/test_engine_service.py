"""The whole workflow against the real fixture backends, with the offline browser double."""

import json
import sqlite3
import threading

import pytest

from releasepilot.engine.errors import Refused
from releasepilot.engine.spec import load
from releasepilot.engine.store import Store

from .engine_support import run, service, target


def rows(workspace, database, table):
    with sqlite3.connect(workspace / database) as db:
        return db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


@pytest.mark.parametrize(
    "app,scenario",
    [
        ("inventory", "reserve-widgets"),
        ("inventory", "reserve-gadgets"),
        ("billing", "team-plan"),
        ("billing", "starter-plan"),
    ],
)
def test_a_correct_application_passes(tmp_path, app, scenario):
    with target(app, tmp_path) as running:
        s, _ = service(tmp_path, running, app)
        report = run(running.verify(s, scenario))
    assert report["verdict"] == "pass" and report["incident"] is None and report["proposal"] is None
    assert report["writes_dispatched"] == 1


def inventory(tmp_path, fault="", scenario="reserve-widgets", **browser):
    with target("inventory", tmp_path, fault=fault) as running:
        s, _b = service(tmp_path, running, "inventory", **browser)
        report = run(running.verify(s, scenario))
        report["_rows"] = rows(running.workspace, "state.sqlite", "reservations")
    return report


@pytest.mark.parametrize(
    "fault,verdict,category",
    [
        ("http500", "failed_request", "response_failed"),
        ("drop_write", "functional_regression", "entity_not_found"),
        ("ui_wrong", "functional_regression", "assertion_failed"),
        ("evidence_down", "inconclusive", "evidence_incomplete"),
    ],
)
def test_faults_are_classified_from_evidence(tmp_path, fault, verdict, category):
    report = inventory(tmp_path, fault)
    assert (report["verdict"], report["incident"]["category"]) == (verdict, category), report["assertions"]
    assert report["proposal"] is None  # none of these has a declared repair


def test_two_controls_with_the_declared_name_abstain_before_writing(tmp_path):
    def duplicate(session):
        original = session.observe

        async def observe():
            page = await original()
            extra = session.node("button", "Reserve stock", "e9")
            return type(page)(page.url, (*page.nodes, extra))

        session.observe = observe

    report = inventory(tmp_path, extra=duplicate)
    assert (report["verdict"], report["incident"]["category"]) == ("inconclusive", "control_unresolved")
    assert report["writes_dispatched"] == 0 and report["_rows"] == 0


def test_a_lost_reply_after_the_write_is_not_repeated_and_evidence_still_decides(tmp_path):
    report = inventory(tmp_path, fail_click="after")
    assert report["write_uncertain"] and report["writes_dispatched"] == 1 and report["_rows"] == 1
    # Every independent check was complete and correct, so the outcome is known.
    assert report["verdict"] == "pass"


def test_an_uncertain_write_with_steps_still_to_run_cannot_pass(tmp_path):
    with target("inventory", tmp_path) as running:
        path = running.profile.parent / "scenarios/reserve-widgets.json"
        contract = json.loads(path.read_text())
        contract["steps"].append(
            {
                "effect": "read_only",
                "action": "select",
                "target": {"role": "combobox", "name": "Item"},
                "value": "{input.sku}",
            }
        )
        path.write_text(json.dumps(contract))
        s, _ = service(tmp_path, running, "inventory", fail_click="after")
        report = run(running.verify(s, "reserve-widgets", review=load(running.profile).sha256))
    assert (report["verdict"], report["reason_code"]) == ("inconclusive", "write_uncertain")


def test_a_click_that_never_arrived_is_not_reported_as_a_defect(tmp_path):
    report = inventory(tmp_path, fail_click="before")
    assert report["verdict"] == "inconclusive" and report["_rows"] == 0
    assert "response-ok" in report["incident"]["unresolved_assertions"]


def test_unmet_preconditions_stop_before_any_write(tmp_path):
    with target("inventory", tmp_path) as running:
        with sqlite3.connect(running.workspace / "state.sqlite") as db:
            db.execute("UPDATE stock SET available = 1")
        s, b = service(tmp_path, running, "inventory")
        report = run(running.verify(s, "reserve-widgets"))
    assert report["reason_code"] == "precondition_unmet" and b.sessions == []


def test_an_unreachable_target_is_not_a_pass(tmp_path):
    with target("inventory", tmp_path) as running:
        pass  # the server has stopped
    s, b = service(tmp_path, running, "inventory")
    report = run(running.verify(s, "reserve-widgets"))
    assert (report["verdict"], report["reason_code"]) == ("service_unavailable", "target_unreachable")
    assert b.sessions == []


@pytest.mark.parametrize(
    "token,detail", [(None, "secret_not_configured"), ("wrong", "authentication_failed")]
)
def test_evidence_that_cannot_authenticate_is_inconclusive(tmp_path, token, detail):
    with target("billing", tmp_path) as running:
        running.environ.pop("BILLING_READ_TOKEN")
        if token:
            running.environ["BILLING_READ_TOKEN"] = token
        s, _ = service(tmp_path, running, "billing")
        report = run(running.verify(s, "team-plan"))
    assert report["verdict"] == "inconclusive"
    assert detail in {a["code"] for a in report["assertions"]}
    assert "local-read-token" not in json.dumps(report)


def test_a_duplicate_submission_is_detected(tmp_path):
    with target("billing", tmp_path, fault="double_write") as running:
        s, _ = service(tmp_path, running, "billing")
        report = run(running.verify(s, "team-plan"))
    assert report["verdict"] == "functional_regression"
    assert "exactly-one" in report["incident"]["failed_assertions"]


def test_reports_keep_only_asserted_values(tmp_path):
    with target("billing", tmp_path) as running:
        s, _ = service(tmp_path, running, "billing")
        report = run(running.verify(s, "team-plan"))
    stored = next(e for e in report["evidence"] if e["ref"] == "subscriptions")
    assert "/data/0/monthly_cents" in stored["payload"] and stored["provenance"]["sha256"]
    ids = {e["evidence_id"] for e in report["evidence"]}
    assert all(a["evidence_id"] in ids for a in report["assertions"])


# -- approval, execution and recovery --------------------------------------


def rules(running):
    return json.loads((running.workspace / "rules.json").read_text())["units_multiplier"]


def approve(s, report):
    return s.approve(report["run_id"], report["proposal"]["digest"], "op")


def refused(code, call):
    with pytest.raises(Refused) as caught:
        call()
    assert caught.value.code == code, caught.value


def test_approved_repair_is_applied_once_and_verified_independently(proposed):
    s, running, report = proposed
    assert rules(running) == 2  # proposing writes nothing
    approve(s, report)
    done = run(s.execute(report["run_id"]))
    assert done["recovery"] == "failed" and done["remediation_outcome"] == "succeeded" and rules(running) == 1
    [verification] = done["verifications"]
    assert verification["verdict"] == "functional_regression"
    assert verification["correlation_id"] == report["correlation_id"]
    refused("not_approved", lambda: run(s.execute(report["run_id"])))
    again = run(s.reverify(report["run_id"]))
    assert len(again["verifications"]) == 2
    assert [h["to_state"] for h in again["approval"]["history"]] == [
        "proposed",
        "approved",
        "claimed",
        "succeeded",
    ]


def test_nothing_runs_without_approval(proposed):
    s, running, report = proposed
    refused("not_approved", lambda: run(s.execute(report["run_id"])))
    refused("digest_mismatch", lambda: s.approve(report["run_id"], "0" * 64, "op"))
    assert rules(running) == 2


def test_rejection_is_final(proposed):
    s, running, report = proposed
    assert s.reject(report["run_id"], "op")["recovery"] == "rejected"
    refused("state_conflict", lambda: approve(s, report))
    refused("not_approved", lambda: run(s.execute(report["run_id"])))
    assert rules(running) == 2


def test_an_approval_belongs_to_one_run(proposed):
    s, running, report = proposed
    other = run(running.verify(s, "reserve-widgets"))
    refused("digest_mismatch", lambda: s.approve(other["run_id"], report["proposal"]["digest"], "op"))


def test_expired_approval_cannot_execute(proposed, monkeypatch):
    s, running, report = proposed
    approve(s, report)
    import releasepilot.engine.service as module

    later = report["proposal"]["expires_at"] + 1
    monkeypatch.setattr(module.time, "time", lambda: later)
    refused("approval_expired", lambda: run(s.execute(report["run_id"])))
    assert rules(running) == 2 and s.report(report["run_id"])["approval"]["state"] == "expired"


def change_base(running):
    (running.workspace / "rules.json").write_text('{"units_multiplier": 7}\n')


def change_artifact(running):
    (running.profile.parent / "reviewed/rules.json").write_text('{"units_multiplier": 9}\n')


def change_contract(running):
    path = running.profile.parent / "scenarios/reserve-widgets.json"
    path.write_text(path.read_text().replace("A reservation", "Some reservation"))


def change_profile(running):
    doc = json.loads(running.profile.read_text())
    doc["policy"] = {"version": "2"}
    running.profile.write_text(json.dumps(doc))


@pytest.mark.parametrize(
    "change,code",
    [
        (change_base, "base_changed"),
        (change_artifact, "artifact_changed"),
        (change_contract, "target_changed"),
        (change_profile, "target_changed"),
    ],
)
def test_any_change_after_approval_invalidates_it(proposed, change, code):
    s, running, report = proposed
    approve(s, report)
    change(running)
    before = (running.workspace / "rules.json").read_bytes()
    refused(code, lambda: run(s.execute(report["run_id"])))
    assert (running.workspace / "rules.json").read_bytes() == before
    assert s.report(report["run_id"])["approval"]["state"] == "invalidated"


def test_a_symlinked_workspace_file_is_never_written_through(proposed, tmp_path):
    s, running, report = proposed
    approve(s, report)
    outside = tmp_path / "outside.json"
    outside.write_bytes((running.workspace / "rules.json").read_bytes())
    (running.workspace / "rules.json").unlink()
    (running.workspace / "rules.json").symlink_to(outside)
    refused("symlink_refused", lambda: run(s.execute(report["run_id"])))
    assert "2" in outside.read_text()


def test_tampered_intent_is_refused(proposed):
    s, _running, report = proposed
    approve(s, report)
    with s.store.transaction() as db:
        db.execute("UPDATE operations SET body = replace(body, 'rules.json', 'other.json')")
    refused("intent_altered", lambda: run(s.execute(report["run_id"])))


@pytest.mark.parametrize("applied", [False, True])
def test_a_claim_left_by_a_dead_process_is_never_redispatched(proposed, applied):
    s, running, report = proposed
    approve(s, report)
    s.store.transition(report["run_id"], "approved", "claimed")  # the process dies here
    if applied:  # ...or after the write but before recording it
        (running.workspace / "rules.json").write_bytes(
            (running.profile.parent / "reviewed/rules.json").read_bytes()
        )
    refused("claim_unresolved", lambda: run(s.execute(report["run_id"])))
    done = s.reconcile(report["run_id"])
    assert done["receipt"]["observed"] == ("artifact" if applied else "base")
    assert done["recovery"] == "remediation_unconfirmed"
    refused("not_approved", lambda: run(s.execute(report["run_id"])))
    checked = run(s.reverify(report["run_id"]))
    # The original record is still wrong, regardless of the file receipt.
    assert checked["recovery"] == "remediation_unconfirmed"
    assert checked["verifications"][-1]["verdict"] == "functional_regression"


def test_a_failure_after_the_write_is_unconfirmed(proposed, monkeypatch):
    s, _running, report = proposed
    approve(s, report)
    adapter = s.adapters["apply_reviewed_file"]
    real = adapter.execute

    def crash_after(*args):
        real(*args)
        raise OSError("disk reply lost")

    monkeypatch.setattr(adapter, "execute", crash_after)
    done = run(s.execute(report["run_id"]))
    assert done["approval"]["state"] == "unconfirmed" and done["receipt"]["observed"] == "artifact"
    assert done["recovery"] == "remediation_unconfirmed"


def test_concurrent_claims_have_exactly_one_winner(proposed):
    s, _, report = proposed
    approve(s, report)
    outcomes, barrier = [], threading.Barrier(8)

    def claim():
        barrier.wait()
        try:
            Store(s.store.directory).transition(report["run_id"], "approved", "claimed", unexpired=True)
            outcomes.append("won")
        except (Refused, sqlite3.OperationalError):
            outcomes.append("lost")

    threads = [threading.Thread(target=claim) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert outcomes.count("won") == 1 and len(outcomes) == 8


def test_a_held_run_lock_refuses_a_second_executor(proposed):
    s, _, report = proposed
    approve(s, report)
    with s._lock(report["run_id"]):
        refused("run_busy", lambda: run(s.execute(report["run_id"])))


def test_invalid_transitions_and_ids_are_refused(proposed):
    s, _, report = proposed
    refused("invalid_transition", lambda: s.store.transition(report["run_id"], "proposed", "succeeded"))
    refused("state_conflict", lambda: s.store.transition(report["run_id"], "approved", "claimed"))
    refused("nothing_to_reconcile", lambda: s.reconcile(report["run_id"]))
    refused("nothing_to_verify", lambda: run(s.reverify(report["run_id"])))
    refused("malformed_run_id", lambda: s.reconcile(report["run_id"].upper()))


def test_a_corrupt_report_file_is_rebuilt_from_the_database(proposed):
    s, _, report = proposed
    path = s.store.directory / "engine-runs" / report["run_id"] / "report.json"
    path.write_text("{broken")
    s.report(report["run_id"])
    assert json.loads(path.read_text())["run_id"] == report["run_id"]


def test_state_from_a_newer_version_is_refused(tmp_path):
    Store(tmp_path / "s")
    with sqlite3.connect(tmp_path / "s/engine.sqlite") as db:
        db.execute("PRAGMA user_version = 9")
    refused("unsupported_state_version", lambda: Store(tmp_path / "s"))


def test_purge_keeps_live_approvals(proposed):
    s, _running, report = proposed
    approve(s, report)
    assert s.purge(0) == []
    s.store.transition(report["run_id"], "approved", "invalidated")
    assert s.purge(1) == []
    assert s.purge(0) == [report["run_id"]]
    refused("unknown_run", lambda: s.report(report["run_id"]))
    assert not (s.store.directory / "engine-runs" / report["run_id"]).exists()


def test_a_missing_workspace_variable_does_not_burn_the_approval(proposed):
    s, running, report = proposed
    approve(s, report)
    saved = running.environ.pop("RP_INVENTORY_WORKSPACE")
    refused("workspace_not_configured", lambda: run(s.execute(report["run_id"])))
    assert s.report(report["run_id"])["approval"]["state"] == "approved"
    running.environ["RP_INVENTORY_WORKSPACE"] = saved
    done = run(s.execute(report["run_id"]))
    assert done["remediation_outcome"] == "succeeded" and done["recovery"] == "failed"


def test_a_busy_workspace_executes_nothing(proposed, monkeypatch):
    s, running, report = proposed
    approve(s, report)
    import releasepilot.engine.remediation as module

    def busy(self, *args, **kwargs):
        raise module.Timeout(self.lock_file)

    monkeypatch.setattr(module.FileLock, "acquire", busy)
    monkeypatch.setattr(s, "_lock", lambda run_id: __import__("contextlib").nullcontext())
    done = run(s.execute(report["run_id"]))
    assert done["recovery"] == "not_executed" and rules(running) == 2
