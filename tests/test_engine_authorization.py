"""Every refusal branch around approval, execution and recovery verification, plus the CLI."""

import json
import os
import re
import shutil

import pytest

from releasepilot import cli
from releasepilot.engine.errors import PreconditionFailed, Refused
from releasepilot.engine.remediation import MAX_ARTIFACT_BYTES, ReviewedFile
from releasepilot.engine.spec import load
from releasepilot.files import home

from .engine_support import run, service, target
from .fake_browser import FakeBrowser
from .test_engine_service import approve, refused, rules


@pytest.fixture
def adapter(tmp_path):
    with target("inventory", tmp_path, defect=True) as running:
        loaded = load(running.profile)
        files = ReviewedFile(tmp_path)
        yield files, loaded, loaded.profile.remediations[0], running


def plan_refused(code, adapter):
    files, loaded, declared, running = adapter
    with pytest.raises(Refused) as caught:
        files.plan(loaded, declared, running.environ)
    assert caught.value.code == code


def test_adapter_plans_only_from_a_reviewed_plain_file(adapter):
    _, _, _, running = adapter
    live = running.workspace / "rules.json"
    seeded = live.read_bytes()
    live.write_bytes((running.profile.parent / "reviewed/rules.json").read_bytes())
    plan_refused("already_applied", adapter)
    live.write_bytes(b'{"units_multiplier": 3}')
    plan_refused("base_revision_not_reviewed", adapter)
    live.write_bytes(b" " * (MAX_ARTIFACT_BYTES + 1))
    plan_refused("file_too_large", adapter)
    live.unlink()
    plan_refused("file_missing", adapter)
    other = running.workspace / "other.json"
    other.write_bytes(seeded)
    os.link(other, live)  # a second name for the same inode
    plan_refused("not_a_plain_file", adapter)


def test_observation_describes_the_file_without_claiming_authorship(adapter):
    files, loaded, declared, running = adapter
    plan = files.plan(loaded, declared, running.environ)
    live = running.workspace / "rules.json"
    assert files.observe(loaded, plan, running.environ) == "base"
    live.write_bytes(b"{}")
    assert files.observe(loaded, plan, running.environ) == "other"
    assert files.observe(loaded, plan, {}) == "unreadable"
    with pytest.raises(PreconditionFailed):
        files.execute(loaded, plan, running.environ)
    assert live.read_bytes() == b"{}"


def test_an_unreviewed_base_gets_no_proposal(tmp_path):
    with target("inventory", tmp_path, defect=True) as running:
        (running.workspace / "rules.json").write_text('{"units_multiplier": 5}')
        s, _ = service(tmp_path, running, "inventory")
        report = run(running.verify(s, "reserve-widgets"))
    assert report["proposal"] is None and report["proposal_unavailable"] == "base_revision_not_reviewed"
    assert report["incident"]["actionable"] is False


def test_a_passing_run_cannot_be_approved(tmp_path):
    with target("inventory", tmp_path) as running:
        s, _ = service(tmp_path, running, "inventory")
        report = run(running.verify(s, "reserve-widgets"))
        refused("no_proposal", lambda: s.approve(report["run_id"], "0" * 64, "op"))


def test_approving_twice_is_idempotent(proposed):
    s, _, report = proposed
    first = approve(s, report)
    second = approve(s, report)
    assert first["approval"]["history"] == second["approval"]["history"]


def test_an_expired_proposal_cannot_be_approved(proposed, monkeypatch):
    s, _, report = proposed
    import releasepilot.engine.service as module

    later = report["proposal"]["expires_at"] + 1
    monkeypatch.setattr(module.time, "time", lambda: later)
    refused("approval_expired", lambda: approve(s, report))


def test_a_profile_that_no_longer_loads_invalidates(proposed):
    s, running, report = proposed
    approve(s, report)
    running.profile.write_text("{")
    refused("target_changed", lambda: run(s.execute(report["run_id"])))
    assert rules(running) == 2


def test_reconcile_with_an_unloadable_profile_records_unreadable(proposed):
    s, running, report = proposed
    approve(s, report)
    s.store.transition(report["run_id"], "approved", "claimed")
    running.profile.unlink()
    assert s.reconcile(report["run_id"])["receipt"]["observed"] == "unreadable"


def test_reconcile_and_reverify_respect_the_run_lock(proposed):
    s, _, report = proposed
    with s._lock(report["run_id"]):
        refused("run_busy", lambda: s.reconcile(report["run_id"]))
        refused("run_busy", lambda: run(s.reverify(report["run_id"])))


def test_a_verifier_that_fails_is_inconclusive_not_a_failed_repair(proposed):
    s, running, report = proposed
    approve(s, report)

    class Broken:
        def open(self, pins, tool_seconds):
            raise RuntimeError("browser gone")

    s.browser = Broken()
    real = s.adapters["apply_reviewed_file"].execute

    def lose_source(*args):
        receipt = real(*args)
        (running.workspace / "state.sqlite").rename(running.workspace / "missing.sqlite")
        return receipt

    s.adapters["apply_reviewed_file"].execute = lose_source
    done = run(s.execute(report["run_id"]))
    assert done["approval"]["state"] == "succeeded"
    assert done["recovery"] == "verification_inconclusive"
    assert done["original_verification"]["reason_code"] == "storage_unavailable"


def test_recovery_cannot_be_verified_against_a_changed_contract(proposed):
    s, running, report = proposed
    approve(s, report)
    run(s.execute(report["run_id"]))
    path = running.profile.parent / "scenarios/reserve-widgets.json"
    path.write_text(path.read_text().replace('"equals",\n      "expected": 3', '"gte",\n      "expected": 1'))
    again = run(s.reverify(report["run_id"]))
    assert again["verifications"][-1]["reason_code"] == "contract_changed"
    assert again["recovery"] == "verification_inconclusive"


def command(capsys, *args):
    with pytest.raises(SystemExit) as caught:
        cli.main(["target", *args])
    out, err = capsys.readouterr()
    return caught.value.code, out, err


def test_the_command_line_covers_the_whole_workflow(tmp_path, capsys, monkeypatch):
    import releasepilot.engine.service as module

    monkeypatch.setattr(module, "PlaywrightBrowser", lambda: FakeBrowser("inventory"))
    with target("inventory", tmp_path, defect=True) as running:
        for key, value in running.environ.items():
            monkeypatch.setenv(key, value)
        profile = str(running.profile)
        code, out, _ = command(capsys, "validate", profile)
        assert code == 0 and "reserve-widgets" in out
        code, out, _ = command(
            capsys,
            "verify",
            profile,
            "reserve-widgets",
            "--grant",
            running.authorize(home(), "reserve-widgets"),
        )
        assert code == 1 and "functional_regression" in out
        rid = re.search(r"Run `([0-9a-f-]{36})`", out)[1]
        digest = re.search(r"Digest: `([0-9a-f]{64})`", out)[1]
        assert command(capsys, "execute", rid)[0] == 2
        assert command(capsys, "approve", rid, "--digest", digest, "--operator", "me")[0] == 0
        code, out, _ = command(capsys, "execute", rid)
        assert code == 1 and "Recovery: **failed**" in out and "attempt 1: functional_regression" in out
        assert command(capsys, "reverify", rid)[0] == 1
        code, out, _ = command(capsys, "show", rid, "--json")
        assert json.loads(out)["approval"]["decided_by"] == "me"
        assert "nothing_to_reconcile" in command(capsys, "reconcile", rid)[2]
        assert command(capsys, "reject", rid)[0] == 2
        code, out, _ = command(
            capsys,
            "verify",
            profile,
            "reserve-gadgets",
            "--grant",
            running.authorize(home(), "reserve-gadgets"),
        )
        assert code == 0
        assert rid in json.loads(command(capsys, "purge", "--older-than-days", "0")[1])["removed"]
    assert "properties" in command(capsys, "schema")[1]
    code, _, err = command(capsys, "validate", str(tmp_path / "none.json"))
    assert code == 2 and err.startswith("file_missing")
    shutil.rmtree(tmp_path / "inventory-target")


def test_inconclusive_has_its_own_exit_status(tmp_path, capsys, monkeypatch):
    import releasepilot.engine.service as module

    monkeypatch.setattr(module, "PlaywrightBrowser", lambda: FakeBrowser("inventory"))
    with target("inventory", tmp_path, fault="evidence_down") as running:
        for key, value in running.environ.items():
            monkeypatch.setenv(key, value)
        code, out, _ = command(
            capsys,
            "verify",
            str(running.profile),
            "reserve-widgets",
            "--grant",
            running.authorize(home(), "reserve-widgets"),
        )
    assert code == 3 and "not a pass" in out
