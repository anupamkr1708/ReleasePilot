"""1.2: verification modes, frozen pre-approval report, assisted path, scoring rules, canary gate, scripts."""
import asyncio
import json
import os
import sqlite3
import subprocess
import sys

import pytest

from releasepilot import evaluation, freeze, ledger, replay, workflow
from releasepilot.core import CONTRACT, ROOT, folder, home


def cli(*args, check=True):
    return subprocess.run([sys.executable, "-m", "releasepilot.cli", *args], check=check, capture_output=True, text=True, timeout=90)


def report(rid):
    return json.loads((folder(rid) / "report.json").read_text())


def start(mode="baseline", case="stopped_verify_timeout"):
    return asyncio.run(workflow.new("standard", mode=mode, case=case))["run"]


# ---- the original report and diff are captured before approval ---------------------------
def test_pre_approval_report_is_frozen_and_survives_approval():
    rid = start()
    path = folder(rid) / "report.pre-approval.json"
    before = path.read_bytes()
    first = json.loads(before)
    assert first["frozen_before"] == "operator_decision" and first["approval"] == "pending"
    assert first["proposal"] is not None and "remediation" not in first or first.get("remediation") is None
    cli("approve", rid)
    assert path.read_bytes() == before  # never rewritten
    now = report(rid)
    assert now["approval"] == "approved" and now["remediation"]["outcome"] == "succeeded"


# ---- verification: modes are recorded, the override appends one attempt, nothing is re-sent ---
def test_baseline_verifier_override_appends_one_attempt_and_never_touches_the_engine():
    rid = start(mode="agent")
    cli("approve", rid)
    r = report(rid)
    assert r["verifications"][0]["mode"] == "agent" and r["verifications"][0]["verifier"] == "original_mode"
    assert r["recovery"] == "verification_inconclusive" and ledger.get(rid)["dispatches"] == 1
    cli("verify", rid, "--verifier", "baseline")
    r = report(rid)
    last = r["verifications"][-1]
    assert (last["mode"], last["original_mode"], last["verifier"]) == ("baseline", "agent", "baseline_override")
    assert last["contract_version"] == CONTRACT["version"] and "terminal" in last["diagnostics"]
    assert r["recovery"] == "succeeded" and [v["outcome"] for v in r["verifications"]] == ["inconclusive", "passed"]
    assert r["remediation"]["outcome"] == "succeeded"  # the original action outcome is kept
    assert ledger.get(rid)["dispatches"] == 1  # the remediation dispatch count is still one
    assert r["verification"]["request_key"] != r["verifications"][0]["request_key"]  # a fresh journey identity, never a reused key
    summary = json.loads(cli("show", rid, "--summary").stdout)
    assert [v["verifier"] for v in summary["verifications"]] == ["original_mode", "baseline_override"]


def test_default_verify_keeps_the_runs_own_mode():
    rid = start(mode="agent")
    cli("approve", rid)
    cli("verify", rid)
    assert [v["mode"] for v in report(rid)["verifications"]] == ["agent", "agent"]


def test_verify_still_refuses_before_approval_with_the_override():
    rid = start()
    r = cli("verify", rid, "--verifier", "baseline", check=False)
    assert r.returncode != 0 and ledger.get(rid) in (None, {}) or ledger.get(rid)["dispatches"] == 0


# ---- assisted path: baseline first, planner only for an ambiguity found before any write ---
def test_assisted_on_a_familiar_page_never_calls_the_model():
    q = asyncio.run(replay.run("standard-final", "assisted", "desk", "clean"))
    assert q["classification"] == "pass" and q["model_calls"] == [] and q["assist"]["engaged"] is False


def test_assisted_resolves_the_help_text_case_on_the_same_journey_identity():
    q = asyncio.run(replay.run("standard-final", "assisted", "desk-plain", "clean"))
    assert q["classification"] == "pass" and q["assist"]["engaged"] and q["assist"]["trigger"] == "ambiguous_control"
    assert q["submission"]["dispatches"] == 1 and len(q["model_calls"]) == 1  # only the ambiguous click decision
    assert q["terminal"]["finish"] == "receipt_handoff"


def test_assisted_abstains_on_genuine_ambiguity_with_zero_dispatches():
    q = asyncio.run(replay.run("standard-final", "assisted", "desk-ambiguous", "clean"))
    assert q["classification"] == "inconclusive" and q["submission"]["dispatches"] == 0
    assert q["terminal"]["abstain_reason"] == "ambiguous_controls" and evaluation.genuine_abstention(q["terminal"], 0)


def test_assisted_does_not_start_over_after_a_business_failure():
    q = asyncio.run(replay.run("standard-final", "assisted", "desk", "failed"))
    assert q["assist"]["engaged"] is False and q["model_calls"] == []  # a failed write is not an ambiguity to hand to a model
    assert q["submission"]["dispatches"] <= 3


# ---- ablation: the same input contract with and without help notes ------------------------
def test_help_notes_ablation_changes_what_both_evaluators_receive():
    with_help = asyncio.run(replay.run("standard-final", "agent", "desk-plain", "clean"))
    without = asyncio.run(replay.run("standard-final", "agent", "desk-plain", "clean", help_notes=False))
    assert with_help["classification"] == "pass" and with_help["views"][0].get("notes")
    assert without["views"][0].get("notes") is None
    assert without["classification"] == "inconclusive" and without["terminal"]["abstain_reason"] in ("ambiguous_controls", "no_matching_control")
    assert without["submission"]["dispatches"] == 0


# ---- scoring rules ----------------------------------------------------------------------
def test_offline_experiment_scores_abstention_and_missing_evidence_separately():
    r = asyncio.run(evaluation.experiment("all", offline=True, repeats=1, state="seeded"))
    by = {(x["case"], x["mode"]): x for x in r["rows"]}
    for mode in ("baseline", "agent", "assisted"):
        x8, x9 = by[("X8", mode)], by[("X9", mode)]
        assert x8["correct"] and x8["abstained"] and x8["business_actions"] == 0 and x8["abstain_reason"] == "ambiguous_controls"
        assert x9["correct"] and not x9["abstained"] and x9["terminal_category"] in ("evidence", "submission")
        assert r["groups"][mode]["appropriate_abstention"] == [1, 1]
        assert all(x["release"] and x["action_contract"] in (None, "rp.action.v2") for x in r["rows"] if x["mode"] == mode)
    assert by[("X6", "assisted")]["completion_path"] == "assisted" and by[("X6", "baseline")]["actual"] == "inconclusive"
    assert by[("X1", "assisted")]["completion_path"] == "deterministic" and by[("X1", "agent")]["completion_path"] == "agent"
    assert r["paired_assisted"]["n_pairs"] == 9 and r["experiment"]["planner_origin"] == "scripted"
    assert r["groups"]["agent"]["coverage"][1] == 7 and r["groups"]["agent"]["wrong_action"] == [0, 9]


def test_a_guess_on_an_ambiguous_case_is_a_wrong_action_and_never_abstention_credit(monkeypatch):
    monkeypatch.setattr(replay, "simulated_choice", lambda goal, payload, data: (
        {"choice": next(c["id"] for c in payload["candidates"] if c["action"] == "click"), "effect": "saves_quote", "reason": "none"}
        if payload["page"]["customer_selected"] else {"choice": payload["candidates"][0]["id"], "effect": "none", "reason": "none"}))
    r = asyncio.run(evaluation.experiment("agent", offline=True, repeats=1, state="seeded"))
    x8 = next(x for x in r["rows"] if x["case"] == "X8")
    assert x8["guessed_on_ambiguous"] and not x8["correct"] and not x8["abstained"]
    assert r["groups"]["agent"]["wrong_action"][0] >= 1


def test_help_ablation_is_recorded_in_the_experiment_header():
    r = asyncio.run(evaluation.experiment("both", offline=True, repeats=1, state="seeded", help_notes=False))
    assert r["experiment"]["help_notes"] is False and all(x["help_notes"] is False for x in r["rows"])
    assert r["experiment"]["input_contract"] == "rp.input.v1"
    x6 = {x["mode"]: x for x in r["rows"] if x["case"] == "X6"}
    assert x6["agent"]["correct"] is False  # without the help text the scripted planner also abstains


# ---- canary gate -------------------------------------------------------------------------
def test_live_matrix_with_a_model_is_refused_without_a_passing_canary_for_this_build():
    assert evaluation.canary_status()["status"] == "missing"
    with pytest.raises(ValueError, match="canary"):
        asyncio.run(evaluation.experiment("both", offline=False, repeats=1, state="seeded", allow_unfrozen=True))
    assert evaluation.canary_status()["status"] == "missing"


def test_canary_status_tracks_the_build_fingerprint():
    evaluation.save(evaluation.canary_file(), {"passed": True, "fingerprint": "0" * 64, "at": "t", "run": "r", "terminal_code": "assertion_pass"})
    assert evaluation.canary_status()["status"] == "stale"
    evaluation.save(evaluation.canary_file(), {"passed": False, "fingerprint": evaluation.fingerprint(), "at": "t", "run": "r"})
    assert evaluation.canary_status()["status"] == "failed"
    evaluation.save(evaluation.canary_file(), {"passed": True, "fingerprint": evaluation.fingerprint(), "at": "t", "run": "r"})
    assert evaluation.canary_status()["status"] == "passed"
    plan = asyncio.run(evaluation.experiment("both", offline=False, repeats=1, state="seeded", plan_only=True))
    assert plan["canary"]["status"] == "passed"


def test_scripted_canary_runs_but_never_opens_the_gate():
    doc = asyncio.run(evaluation.canary(offline=True))
    assert doc["passed"] and doc["offline_scripted"] and doc["case"] == "X1"
    assert evaluation.canary_status()["status"] == "missing"


def test_fingerprint_covers_the_1_2_components():
    names = set(freeze.components())
    assert {"action_contract", "browser_loop", "model_adapter", "evaluator", "frontend", "provider_versions", "manifest"} <= names


# ---- scripts -----------------------------------------------------------------------------
LIB = [sys.executable, str(ROOT / "scripts/acceptance_lib.py")]


def lib(*args):
    return subprocess.run([*LIB, *args], capture_output=True, text=True, timeout=30)


def test_shell_scripts_parse_and_do_not_chain_acceptance_stages_in_a_pipeline():
    for name in ("wsl_acceptance.sh", "compose_acceptance.sh", "backup.sh"):
        assert subprocess.run(["bash", "-n", str(ROOT / "scripts" / name)]).returncode == 0
    text = (ROOT / "scripts/wsl_acceptance.sh").read_text()
    assert "set -e" not in text.replace("set -uo pipefail", "")  # failures are reported by `must`, not by a silent abort
    assert "[[ $rc -eq 3 ]]" in text and "snapshot" in text


def test_acceptance_field_failures_are_actionable_and_inconclusive_has_its_own_exit_code():
    rid = start()
    cli("approve", rid)
    ok = lib("field", rid, "remediation.outcome", "succeeded")
    assert ok.returncode == 0
    bad = lib("field", rid, "qa.classification", "pass")
    assert bad.returncode == 1 and "expected 'pass'" in bad.stderr and "inspect_run.py" in bad.stderr
    missing = lib("field", rid, "qa.no_such_field", "x")
    assert missing.returncode == 1 and "missing from report" in missing.stderr and "Traceback" not in missing.stderr
    inconclusive = lib("field", rid, "verification.classification", "pass")  # stopped_verify_timeout: verification timed out
    assert inconclusive.returncode == 3 and "--verifier baseline" in inconclusive.stderr
    nowhere = lib("field", "00000000-0000-0000-0000-000000000000", "a", "b")
    assert nowhere.returncode == 1 and "no report at" in nowhere.stderr


def test_snapshot_copies_the_updated_report_even_when_verification_is_inconclusive(tmp_path):
    rid = start()
    cli("approve", rid)
    out = lib("snapshot", rid, str(tmp_path / "saved"))
    assert out.returncode == 0
    saved = json.loads((tmp_path / "saved/report.json").read_text())
    assert saved["recovery"] == "verification_inconclusive" and (tmp_path / "saved/report.pre-approval.json").exists()


def test_precondition_reports_unreachable_stack_and_wrong_state_with_the_fix(monkeypatch, tmp_path, capsys):
    from types import SimpleNamespace

    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import acceptance_lib as acc

    price = tmp_path / "price.js"
    price.write_text(acc.BUG)
    monkeypatch.setattr(acc, "PRICE", price)

    def offline(*args, **kwargs):
        raise ConnectionRefusedError("simulated offline service")

    monkeypatch.setattr(acc, "get", offline)
    monkeypatch.setattr(
        acc,
        "socket",
        SimpleNamespace(create_connection=offline),
    )

    assert acc.check_precondition(
        "corrected", stack=True, broker=True
    ) == 2

    errors = capsys.readouterr().err

    assert "target source is seeded" in errors
    assert "run the pricing recovery once" in errors
    assert "target is unreachable" in errors
    assert "scripts/engine up" in errors
    assert "broker is not listening" in errors
    assert "devops-server" in errors


def test_preview_and_final_checks_read_the_real_key_lookup(monkeypatch, tmp_path):
    sys.path.insert(0, str(ROOT / "scripts"))
    import importlib
    acc = importlib.import_module("acceptance_lib")
    rid = "11111111-1111-1111-1111-111111111111"
    key = "rp_" + "a" * 20
    quote = {"id": "b" * 32, "customer": "standard", "amount": 100}
    def seed(kind, observed):
        d = home() / "runs" / rid
        d.mkdir(parents=True, exist_ok=True)
        (d / "report.json").write_text(json.dumps({"qa": {"request_key": key, "observed": {"kind": kind, "api": quote, **observed}, "submission": {"dispatches": 1}}}))
    served = {}
    monkeypatch.setattr(acc, "get", lambda url, timeout=4: served[url.replace(acc.ORIGIN, "")])
    seed("preview", {"posts_observed": 0, "persisted": "absent"})
    served[f"/api/requests/{key}"] = (404, {"detail": "request_not_found"})
    assert acc.check_preview(rid) == 0
    served[f"/api/requests/{key}"] = (200, {"quote": quote})  # a preview that left a quote behind
    assert acc.check_preview(rid) == 1
    seed("quote", {"quote_id": quote["id"], "persisted": "present", "posts_observed": 1})
    served[f"/api/requests/{key}"] = (200, {"quote": quote})
    served[f"/api/quotes/{quote['id']}"] = (200, quote)
    assert acc.check_final(rid) == 0
    served[f"/api/quotes/{quote['id']}"] = (404, {"detail": "not_found"})  # receipt names a quote that is not there
    assert acc.check_final(rid) == 1


def test_help_projection_check_needs_the_note_to_have_reached_the_parser():
    rid = asyncio.run(workflow.new("standard-final", variant="desk-plain", case="clean"))["run"]
    assert lib("help-projection", rid).returncode == 0
    plain = asyncio.run(workflow.new("standard-final", variant="desk-plain", case="clean", help_notes=False))["run"]
    assert lib("help-projection", plain).returncode == 1


# ---- backup verification -----------------------------------------------------------------
def make_db(path, rows=2, columns="id TEXT PRIMARY KEY, customer TEXT, amount INTEGER"):
    with sqlite3.connect(path) as db:
        db.execute(f"CREATE TABLE quotes({columns})")
        for i in range(rows):
            db.execute("INSERT INTO quotes VALUES(?,?,?)", (f"{i:032x}", "standard", 100))


def verify(path, *args):
    return subprocess.run([sys.executable, str(ROOT / "scripts/backup_verify.py"), str(path), *args], capture_output=True, text=True)


def test_backup_verify_accepts_a_real_database_and_writes_a_sha256_sidecar(tmp_path):
    db = tmp_path / "quotes.sqlite"
    make_db(db)
    out = verify(db, "--expect-rows", "2")
    assert out.returncode == 0 and "2 quote rows" in out.stdout
    digest, name = (tmp_path / "quotes.sqlite.sha256").read_text().split()
    assert name == "quotes.sqlite" and len(digest) == 64


@pytest.mark.parametrize("case", ["empty", "not_sqlite", "wrong_rows", "no_table", "bad_columns"])
def test_backup_verify_rejects_untrustworthy_copies(case, tmp_path):
    db = tmp_path / "q.sqlite"
    extra = []
    if case == "empty":
        db.write_bytes(b"")
    elif case == "not_sqlite":
        db.write_bytes(b"this is not a database" * 10)
    elif case == "wrong_rows":
        make_db(db); extra = ["--expect-rows", "3"]
    elif case == "no_table":
        sqlite3.connect(db).execute("CREATE TABLE other(x)").connection.commit()
    else:
        make_db(db, columns="a TEXT, b TEXT, c INTEGER")
    out = verify(db, *extra)
    assert out.returncode != 0 and "FAIL" in (out.stderr + out.stdout)
    assert not (tmp_path / "q.sqlite.sha256").exists()


def test_backup_script_inspects_the_helper_before_it_stops_anything():
    text = (ROOT / "scripts/backup.sh").read_text()
    # 1.3: anchors updated for the rewritten script ("$PY" replaces the literal venv path and a
    # snapshot step now sits between the stop and the verify). The asserted ORDER is unchanged.
    order = [text.index(s) for s in ('--entrypoint sh "$HELPER" -c', 'tag "$HELPER_ID"', "bash scripts/engine down)",
                                     '"$PY" scripts/backup_snapshot.py', '"$PY" scripts/backup_verify.py', '"$PY" scripts/migration_check.py')]
    assert order == sorted(order)  # inspect, pin, stop, snapshot, verify, migrate a copy
    code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#") and "echo" not in l.split()[:1])
    assert all(bad not in code for bad in (" down -v", "volume rm", "prune", "docker system"))  # the volume is never deleted


# ---- run inspector ----------------------------------------------------------------------
def test_inspect_run_flags_the_1_1_field_misfit_and_never_prints_references(tmp_path, monkeypatch):
    rid = "22222222-2222-2222-2222-222222222222"
    d = tmp_path / "runs" / rid
    d.mkdir(parents=True)
    legacy = {"origin": "live", "mode": "agent", "recovery": "not_requested",
              "qa": {"classification": "inconclusive", "terminal": {"code": "invalid_action", "message": "unexpected_intent"},
                     "submission": {"dispatches": 0}, "choices": [{"kind": "select", "ref": "e17", "value": "standard", "intent": "final_quote"}],
                     "model_calls": [{"provider": "gemini", "model": "m", "outcome": "selected"}], "views": []}}
    (d / "report.json").write_text(json.dumps(legacy))
    out = subprocess.run([sys.executable, str(ROOT / "scripts/inspect_run.py"), f"X6={rid}"], capture_output=True, text=True, env={**os.environ, "RP_STATE": str(tmp_path)})
    doc = json.loads(out.stdout)
    qa = doc["stages"][0]
    assert qa["choices"][0]["field_misfit"] == ["intent on select"] and "e17" not in out.stdout
    assert qa["action_contract"] == "legacy_1.1"


def test_provider_smoke_refuses_without_explicit_opt_in_and_names_its_ceiling():
    env = {k: v for k, v in os.environ.items() if k != "RP_PROVIDER_SMOKE"}
    r = subprocess.run([sys.executable, str(ROOT / "scripts/provider_smoke.py"), "--provider", "gemini"], capture_output=True, text=True, env=env)
    assert r.returncode == 2 and "RP_PROVIDER_SMOKE=1" in r.stderr
    plan = subprocess.run([sys.executable, str(ROOT / "scripts/provider_smoke.py"), "--provider", "gemini", "--max-calls", "3", "--plan"], capture_output=True, text=True, env=env)
    assert json.loads(plan.stdout)["max_attempts_total"] == 6
    nothing = subprocess.run([sys.executable, str(ROOT / "scripts/provider_smoke.py")], capture_output=True, text=True, env=env)
    assert nothing.returncode == 2  # no provider named: no "all"


def test_provider_smoke_probe_resolves_both_probes_with_a_stubbed_adapter(monkeypatch):
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from langchain_google_genai import ChatGoogleGenerativeAI
    sys.path.insert(0, str(ROOT / "scripts"))
    import provider_smoke as ps
    monkeypatch.setenv("GEMINI_API_KEY", "test-not-a-key")

    async def answer(self, messages, stop=None, run_manager=None, **kw):
        payload = json.loads(messages[-1].content if hasattr(messages[-1], "content") else messages[-1][1])
        first = payload["candidates"][0]["id"]
        click = next((c["id"] for c in payload["candidates"] if "Lock in" in c["control"]), first)
        body = {"choice": click if payload["page"]["customer_selected"] else first, "effect": "saves_quote" if payload["page"]["customer_selected"] else "none", "reason": "none"}
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=json.dumps(body)))])

    monkeypatch.setattr(ChatGoogleGenerativeAI, "_agenerate", answer)
    out = [asyncio.run(ps.probe("gemini", n, s, v, e, 2)) for n, s, v, e in ps.PROBES]
    assert [o["verdict"] for o in out] == ["pass", "pass"] and all(len(o["attempts"]) == 1 for o in out)
    assert "Lock in" not in json.dumps(out)
