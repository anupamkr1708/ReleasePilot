import asyncio
import json
import subprocess
import sys
import uuid
import pytest
from releasepilot import ledger, workflow
from releasepilot.core import folder
from releasepilot.devops import start


def proposal():
    rid = str(uuid.uuid4())
    p = {
        "run": rid,
        "origin": "live",
        "target_id": "a" * 64,
        "action": "start_backend",
        "finished": "t",
        "project": "releasepilot",
        "service": "backend",
    }
    ledger.propose(rid, p)
    return rid, p


def test_authority_and_no_duplicate():
    rid, p = proposal()
    svc = {"state": "exited", "id": p["target_id"], "finished": "t"}
    calls = []
    with pytest.raises(ValueError):
        start(rid, lambda: svc, calls.append)
    ledger.decide(rid, "approved")
    assert start(rid, lambda: svc, calls.append) == "started"
    assert start(rid, lambda: svc, calls.append) == "started"
    assert calls == [svc["id"]]


@pytest.mark.parametrize(
    "state,identity,claimed,result",
    [
        ("running", "a", False, "already_running"),
        ("exited", "b", False, "target_changed"),
        ("running", "a", True, "already_running"),
        ("exited", "a", True, "unconfirmed_previous_attempt"),
    ],
)
def test_reconcile_no_second_write(state, identity, claimed, result):
    rid, p = proposal()
    ledger.decide(rid, "approved")
    if claimed:
        assert ledger.claim(rid, p) == "execute"
    assert (
        start(
            rid,
            lambda: {"id": identity * 64, "state": state, "finished": "t"},
            lambda _: pytest.fail("unexpected write"),
        )
        == result
    )


def test_expired_wrong_run_rejected_changed_intent():
    rid, p = proposal()
    with pytest.raises(ValueError):
        ledger.decide(str(uuid.uuid4()), "approved")
    ledger.decide(rid, "approved")
    with pytest.raises(ValueError):
        ledger.claim(rid, {**p, "target_id": "other"})
    with ledger.transaction() as db:
        db.execute("UPDATE actions SET expires=0 WHERE run=?", (rid,))
    with pytest.raises(ValueError, match="expired"):
        ledger.claim(rid, p)
    with pytest.raises(ValueError):
        ledger.decide(rid, "rejected")


def test_reject_keeps_original_verdict():
    d = asyncio.run(workflow.new("standard", case="stopped"))
    assert (
        d["approval"] == "pending"
        and d["incident"]["classification"] == "service_unavailable"
    )
    d = asyncio.run(workflow.invoke(d["run"], None, "rejected"))
    assert d["recovery"] == "rejected" and "verification" not in d
    assert ledger.get(d["run"])["phase"] == "pending"


def test_fresh_process_approval_and_repeated_command():
    d = asyncio.run(workflow.new("standard", case="stopped"))
    args = [sys.executable, "-m", "releasepilot.cli", "approve", d["run"]]
    for _ in range(2):
        subprocess.run(args, check=True, capture_output=True, timeout=60)
    saved = json.loads((folder(d["run"]) / "report.json").read_text())
    assert (
        saved["verification"]["classification"] == "pass"
        and saved["recovery"] == "succeeded"
    )
    assert ledger.get(d["run"])["phase"] == "done"


def test_healthy_service_cannot_close_failed_journey(monkeypatch):
    async def failed(s, verify):
        return {"classification": "functional_regression"}

    monkeypatch.setattr(workflow, "exercise", failed)
    d = asyncio.run(
        workflow.verify(
            {
                "origin": "fixture_replay",
                "remediation": {"result": "started", "ready": True},
            }
        )
    )
    assert d["recovery"] == "failed"


def test_qa_timeout_never_opens_incident():
    d = asyncio.run(workflow.new("standard", case="offline"))
    assert (
        d["incident"] is None
        and d["approval"] == "not_requested"
        and "evidence" not in d
    )


def test_reset_preserves_custom_file(tmp_path, monkeypatch):
    from releasepilot import repair

    p = tmp_path / "price.js"
    monkeypatch.setattr(repair, "PRICE", p)
    p.write_text("my edit")
    with pytest.raises(ValueError):
        repair.reset()
    assert p.read_text() == "my edit"
