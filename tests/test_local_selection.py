"""The C-local pilot end to end against a fake server. Everything here is plumbing, not model evidence."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from releasepilot.engine import hosted
from releasepilot.engine.spec import load
from releasepilot.local import selection, smoke
from releasepilot.local.journal import Journal, read
from releasepilot.local.resources import competing_processes
from releasepilot.local.runtime import LocalError
from releasepilot.local.selection import load_protocol, order_plan
from releasepilot.planning.contracts import compile_catalog
from releasepilot.planning.graph import candidates
from scripts import local_selection as pilot
from scripts import p31_protocol as semantic
from tests.local_support import ROOT, config, fake_binary, fake_model, processes_under, records

pytestmark = pytest.mark.skipif(not Path("/proc/net/tcp").exists(), reason="needs Linux /proc")


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(smoke, "competing_processes", lambda: [])

    def no_application(*_: object, **__: object):
        raise AssertionError("the pilot must not start an application")

    monkeypatch.setattr(hosted, "host", no_application)


def run(tmp_path: Path, monkeypatch, mode: str = "first", *, reverse: bool = False, seconds: float = 8, **kw):
    """One full pass over the real 36-row roster with a fake server and model file."""
    seen = tmp_path / "seen.jsonl"
    binary = fake_binary(tmp_path / "bin")
    model = fake_model(tmp_path / "model.gguf", mode, seen, rows_only=True)
    _, protocol = pilot.reviewed()
    limits = config(request_seconds=seconds)
    monkeypatch.setattr(pilot, "reviewed", lambda: (limits, kw.get("protocol", protocol)))
    out = tmp_path / ("reverse" if reverse else "forward")
    status = pilot.run(binary, model, out, reverse=reverse)
    journal, torn = read(out)
    assert not torn and not processes_under(tmp_path)
    return status, journal, seen


def of(journal: list, kind: str, **match) -> list:
    return [r for r in journal if r["kind"] == kind and all(r.get(k) == v for k, v in match.items())]


def test_freeze_matches_the_tree_and_plan_declares_the_budget():
    report = pilot.plan_report()
    assert len(report["eligible"]) == 14 and report["controls"] == 22
    assert report["max_attempts_per_pass"] == 28 and report["max_requested_output_tokens_per_pass"] == 5376
    assert report["inference_performed"] is False


def test_freeze_drift_is_refused(tmp_path, monkeypatch):
    stale = json.loads(pilot.FREEZE.read_text())
    stale["releasepilot/local/selection.py"] = "0" * 64
    monkeypatch.setattr(pilot, "FREEZE", tmp_path / "freeze.json")
    pilot.FREEZE.write_text(json.dumps(stale))
    with pytest.raises(LocalError, match="freeze_drift"):
        pilot.check()
    assert pilot.main(["plan"]) == 2


def test_order_plan_is_seeded_and_balanced():
    groups = {f"a{i}": "prints" for i in range(7)} | {f"b{i}": "places" for i in range(7)}
    plan = order_plan(groups, 53201)
    assert plan == order_plan(groups, 53201) and sum(plan.values()) == 7
    for target in ("prints", "places"):
        assert sum(plan[k] for k, g in groups.items() if g == target) in (3, 4)


def test_reversing_source_cards_is_normalised_away():
    """The planner sorts eligible IDs, so only the adapter can change the order a model sees."""
    reversed_cases = 0
    for case, row in zip(semantic.manifest().cases, pilot.roster(), strict=True):
        ids = [card.scenario for card in row.catalog.scope.cards]
        reversed_cases += case.reverse and ids != sorted(ids)
        flipped = row.catalog.scope.model_copy(update={"cards": row.catalog.scope.cards[::-1]})
        other = compile_catalog(load(row.path), flipped)
        unrestricted = row.goal.model_copy(update={"facts": (), "scenario": None})
        assert candidates(row.catalog, unrestricted) == candidates(other, unrestricted) == tuple(sorted(ids))
    assert reversed_cases > 0  # some manifest rows really do reverse their source cards


def test_a_full_pass_and_what_crosses_to_the_model(tmp_path, monkeypatch):
    status, journal, seen = run(tmp_path, monkeypatch)
    assert status == "complete"
    end = journal[-1]
    assert end["kind"] == "end" and end["attempts"] == 14 and end["requested_output_tokens"] == 14 * 192
    assert end["shutdown"]["port_closed"]
    assert len(of(journal, "row", arm="C")) == 36
    controls = [r for r in of(journal, "row", arm="C") if r["wall_ms"] is None]
    assert len(controls) == 22 and not any(r["model_calls"] for r in controls)

    messages = [m for m in records(seen, "messages") if "alternatives" in m[1]["content"]]
    assert len(messages) == 14
    from releasepilot.planning.provider import SYSTEM

    hidden = set()
    for row in pilot.roster():
        hidden |= {row.key, row.group} | {card.scenario for card in row.catalog.scope.cards}
    for system, user in messages:
        assert system["content"] == SYSTEM
        data = json.loads(user["content"])
        assert set(data) == {"schema_correction", "objective", "alternatives"}
        for option in data["alternatives"]:
            assert set(option) == {"id", "operation", "attributes"}
            assert option["id"].startswith("k") and len(option["id"]) == 7
        assert not [word for word in hidden if f'"{word}"' in user["content"]]

    # The order on the wire is the order the journal says was shown, both ways round.
    catalogs = {row.key: row.catalog for row in pilot.roster()}
    intents = of(journal, "intent")
    for intent, (_, user) in zip(intents, messages, strict=True):
        wire = [a["operation"] for a in json.loads(user["content"])["alternatives"]]
        assert wire == [catalogs[intent["key"]].entry(s).card.description for s in intent["presented"]]
        assert [a["id"] for a in json.loads(user["content"])["alternatives"]] == intent["aliases"]
    reversed_rows = [i for i in intents if i["presented"] != sorted(i["presented"])]
    assert len(reversed_rows) == 7
    # A first-shown pick maps back to the scenario that was really shown first.
    chosen = {r["key"]: r["scenario"] for r in of(journal, "row", arm="C") if r["wall_ms"] is not None}
    first = {r["key"]: r["scenario"] for r in of(journal, "row", arm="P")}
    for intent in intents:
        assert chosen[intent["key"]] == intent["presented"][0] == first[intent["key"]]


def test_reverse_pass_flips_every_order_and_uses_fresh_aliases(tmp_path, monkeypatch):
    _, forward, _ = run(tmp_path / "a", monkeypatch)
    _, reverse, _ = run(tmp_path / "b", monkeypatch, reverse=True)
    a = {r["key"]: r for r in of(forward, "intent")}
    b = {r["key"]: r for r in of(reverse, "intent")}
    assert a.keys() == b.keys() and len(a) == 14
    for key in a:
        assert b[key]["presented"] == a[key]["presented"][::-1]
        assert not set(a[key]["aliases"]) & set(b[key]["aliases"])


@pytest.mark.parametrize(
    "mode, status, reason, attempts",
    [
        ("clarify", "clarify", "intent_unresolved", 1),
        ("abstain", "abstain", "advisor_abstained", 1),
        ("unknown", "abstain", "unknown_choice", 1),
        ("malformed", "abstain", "invalid_reply", 2),
        ("truncated", "abstain", "invalid_reply", 2),
    ],
)
def test_reply_outcomes(tmp_path, monkeypatch, mode, status, reason, attempts):
    result, journal, _ = run(tmp_path, monkeypatch, mode)
    assert result == "complete"
    scored = [r for r in of(journal, "row", arm="C") if r["wall_ms"] is not None]
    assert {(r["status"], r["reason"], r["model_calls"]) for r in scored} == {(status, reason, attempts)}
    assert journal[-1]["attempts"] == 14 * attempts and not of(journal, "restart")


def test_one_repair_after_a_malformed_reply(tmp_path, monkeypatch):
    _, journal, seen = run(tmp_path, monkeypatch, "malformed_once")
    replies = of(journal, "reply")
    assert [r["outcome"] for r in replies[:2]] == ["malformed", "valid"]
    assert journal[-1]["attempts"] == 15
    users = [m[1]["content"] for m in records(seen, "messages") if "alternatives" in m[1]["content"]]
    assert [json.loads(u)["schema_correction"] for u in users[:2]] == [False, True]
    first, second = of(journal, "intent")[:2]
    assert first["presented"] == second["presented"] and first["aliases"] != second["aliases"]


@pytest.mark.parametrize("mode, reason", [("slow", "deadline"), ("die", "provider_unavailable")])
def test_no_retry_after_unknown_delivery_and_bounded_restarts(tmp_path, monkeypatch, mode, reason):
    status, journal, _ = run(tmp_path, monkeypatch, mode, seconds=0.5)
    assert status == "aborted_restarts"
    scored = [r for r in of(journal, "row", arm="C") if r["wall_ms"] is not None]
    assert [r["model_calls"] for r in scored] == [1, 1, 1, 1]
    assert {r["reason"] for r in scored} == {reason}
    assert all(r["deadline_miss"] == (mode == "slow") for r in scored)
    assert len(of(journal, "restart")) == 3 and len(of(journal, "server")) == 4


def test_budget_and_roster_are_enforced(tmp_path, monkeypatch):
    _, protocol = pilot.reviewed()
    small = protocol.model_copy(update={"max_requested_output_tokens": 192})
    status, journal, _ = run(tmp_path / "a", monkeypatch, protocol=small)
    assert status == "aborted_budget_exhausted" and journal[-1]["attempts"] == 1
    monkeypatch.undo()
    monkeypatch.setattr(smoke, "competing_processes", lambda: [])
    other = protocol.model_copy(update={"eligible_rows": 13})
    status, journal, _ = run(tmp_path / "b", monkeypatch, protocol=other)
    assert status == "aborted_roster_mismatch" and not of(journal, "server")


def test_low_memory_stops_the_pass(tmp_path, monkeypatch):
    real = pilot.Sampler

    def starved(floor: int):
        sampler = real(floor)
        sampler.low.set()
        return sampler

    monkeypatch.setattr(pilot, "Sampler", starved)
    status, journal, _ = run(tmp_path, monkeypatch)
    assert status == "aborted_low_memory" and journal[-1]["attempts"] == 0


def test_existing_directory_and_busy_host_are_refused(tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    argv = ["run", "--runtime", str(fake_binary(tmp_path / "bin")), "--model"]
    argv += [str(fake_model(tmp_path / "m.gguf")), "--out", str(out)]
    monkeypatch.setattr(pilot, "reviewed", lambda: (config(), load_protocol(pilot.DATA / "protocol.json")))
    assert pilot.main(argv) == 2 and not list(out.iterdir())
    monkeypatch.setattr(smoke, "competing_processes", lambda: [(9, "chrome")])
    with pytest.raises(LocalError, match="host_not_ready"):
        pilot.run(tmp_path / "bin/llama-server", tmp_path / "m.gguf", tmp_path / "new", reverse=False)
    assert not (tmp_path / "new").exists()


def test_inspect_and_journal_integrity(tmp_path, monkeypatch, capsys):
    run(tmp_path, monkeypatch)
    out = tmp_path / "forward"
    assert pilot.main(["inspect", str(out)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["status"] == "complete" and summary["replies"] == {"valid": 14}
    path = out / "events.jsonl"
    original = path.read_bytes()
    path.write_bytes(original + b'{"torn')
    assert pilot.inspect(out)["torn_final_record"] is True
    path.write_bytes(original.replace(b'"outcome":"valid"', b'"outcome":"other"', 1))
    with pytest.raises(LocalError, match="journal_corrupt"):
        read(out)
    path.write_bytes(b"nonsense\n")
    with pytest.raises(LocalError, match="journal_corrupt"):
        read(out)
    path.write_bytes(b"")
    with pytest.raises(LocalError, match="empty_run"):
        pilot.inspect(out)
    with pytest.raises(FileExistsError):
        Journal(out)


def test_projection_mismatch_is_a_fault():
    advisor = selection.RecordingAdvisor(
        lambda *a, **k: None,
        None,
        key="x",
        direction="forward",
        seed=1,
        scenarios=("a", "b"),
        descriptions=("one", "two"),
        reverse=False,
        deadline=0,
        max_tokens=192,
        spend=lambda _: None,
    )
    with pytest.raises(LocalError, match="projection_mismatch"):
        advisor.project(json.dumps({"alternatives": [{"operation": "two", "id": "c1"}]}), 1)


def test_sigterm_leaves_a_record_and_no_server(tmp_path):
    if competing_processes():
        pytest.skip("a browser or llama-server is running; the child would refuse to start")
    binary = fake_binary(tmp_path / "bin")
    model = fake_model(tmp_path / "model.gguf", "slow", rows_only=True)
    out = tmp_path / "out"
    argv = [sys.executable, "-m", "scripts.local_selection", "run", "--runtime", str(binary)]
    child = subprocess.Popen(
        [*argv, "--model", str(model), "--out", str(out)], cwd=ROOT, env=dict(os.environ)
    )
    try:
        deadline = time.monotonic() + 60
        journal = out / "events.jsonl"
        while not (journal.exists() and b'"kind":"intent"' in journal.read_bytes()):
            assert child.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        child.send_signal(signal.SIGTERM)
        assert child.wait(timeout=60) == 130
    finally:
        child.kill()
    events, _ = read(out)
    assert events[-1]["kind"] == "end" and events[-1]["status"] == "interrupted"
    assert not processes_under(tmp_path)
