"""P1-A: two legitimate actions, a fair baseline, hygiene of planner inputs, the paired experiment."""
import asyncio
import json
import shutil
import subprocess
import pytest
from releasepilot import baseline, browser, evaluation, freeze, replay
from releasepilot.accessibility import EvidenceError, parse_page
from releasepilot.core import Action, CONTRACT, ROOT, T
from releasepilot.prompt import messages
from .helpers import count_quotes

DESK_PASS = ["desk", "desk-reorder", "desk-wording"]


def run(scenario, mode, variant, case, **kw):
    return asyncio.run(replay.run(scenario, mode, variant, case, **kw))


# ---- preview vs final semantics ------------------------------------------------
@pytest.mark.parametrize("variant", DESK_PASS)
@pytest.mark.parametrize("mode", ["baseline", "agent"])
def test_final_and_preview_journeys_pass_on_familiar_desks(variant, mode):
    final = run("standard-final", mode, variant, "clean")
    preview = run("standard-preview", mode, variant, "clean")
    assert final["classification"] == preview["classification"] == "pass"
    assert final["observed"]["kind"] == "quote" and preview["observed"]["kind"] == "preview"
    assert preview["observed"]["posts_observed"] == 0 and preview["observed"]["estimate"]["amount"] == 100


def test_preview_creates_no_quote_and_reads_the_estimate_independently(env):
    q = asyncio.run(replay.run("member-preview", "baseline", "desk", "bug", backend=env[1]))
    assert q["observed"]["source"] == "estimate_get" and q["observed"]["estimate"]["amount"] == 90
    assert q["observed"]["displayed"] == 100 and q["classification"] == "functional_regression"
    assert count_quotes(env[2]) == 0 and q["submission"]["persisted"] == "absent"


def test_final_goal_is_not_satisfied_by_a_preview_receipt(env):
    """Simulated agent clicks the preview button first; the journey must keep going."""
    q = asyncio.run(replay.run("standard-final", "agent", "desk", "misclick", backend=env[1]))
    assert [c["kind"] for c in q["choices"]] == ["select", "click", "click"]
    assert q["views"][2]["receipt"]["kind"] == "preview"  # the intermediate preview receipt
    assert q["classification"] == "pass" and q["observed"]["kind"] == "quote"
    assert count_quotes(env[2]) == 1 and q["terminal"]["finish"] == "receipt_handoff"


def test_preview_goal_that_submits_a_final_quote_is_a_wrong_action_with_a_recorded_side_effect(env):
    q = asyncio.run(replay.run("standard-preview", "agent", "desk", "misclick", backend=env[1]))
    assert q["classification"] == "inconclusive" and q["terminal"]["code"] == "wrong_business_action"
    assert q["observed"]["persisted"] == "present" and count_quotes(env[2]) == 1
    assert q["classification"] != "pass"


def test_declared_intent_mismatch_is_refused_before_any_click():
    async def planner(goal, view, previous, calls):
        calls.append({"provider": "gemini", "outcome": "selected", "decision": 1})
        if view["selected"] != "standard":
            return Action(kind="select", ref="e17", value="standard")
        return Action(kind="click", ref="e32", intent="final_quote")  # goal is a preview

    q = asyncio.run(_journey("standard-preview", "desk", planner))
    # 1.2: a refused *claim* dispatched nothing, so it is not a wrong business action.
    assert q["terminal"]["code"] == "declared_intent_mismatch" and q["submission"]["dispatches"] == 0
    assert q["effect"]["observed"] == "none" and q["effect"]["declared_intents"] == []
    assert q["steps"].count({"tool": "browser_click", "outcome": "ok"}) == 0


async def _a(x):
    return x


def _journey(scenario, variant, planner, case="clean", **faults):
    backend = replay.MemoryBackend({**replay.DATA[case], **faults})
    session = replay.Session({**replay.DATA[case], **faults}, backend)

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def opened():
        yield session

    return browser.journey(
        scenario, "agent", variant, session_factory=opened, planner=planner,
        lookup=lambda i: _a(backend.by_id(i)), lookup_key=lambda k: _a(backend.by_key(k)),
        lookup_estimate=lambda c: _a(backend.estimate(c)[1]),
    )


def test_multi_button_click_requires_a_declared_intent():
    async def planner(goal, view, previous, calls):
        calls.append({"provider": "gemini", "outcome": "selected", "decision": 1})
        if view["selected"] != "standard":
            return Action(kind="select", ref="e17", value="standard")
        return Action(kind="click", ref="e32")  # no intent on a two-button page

    q = asyncio.run(_journey("standard-final", "desk", planner))
    assert q["classification"] == "inconclusive" and q["terminal"]["code"] == "invalid_action"


def test_receipt_present_before_any_action_cannot_be_evidence():
    q = run("standard", "baseline", "default", "clean", faults={"preload_receipt": True})
    assert q["classification"] == "inconclusive" and q["reason"] == "receipt_before_action"


# ---- fair baseline --------------------------------------------------------------
@pytest.mark.parametrize(
    "name,cls",
    [("Request quote", "final"), ("Calculate price", "final"), ("Request final quote", "final"),
     ("Get my final quote", "final"), ("Preview estimate", "preview"), ("Check estimated price", "preview"),
     ("Just show me the price", "final"), ("Lock in this price", "final"), ("Continue", None), ("Next", None)],
)
def test_baseline_name_rules_are_documented_and_stable(name, cls):
    assert baseline.button_class(name) == cls


@pytest.mark.parametrize(
    "variant,scenario,outcome",
    [("desk", "standard-final", "pass"), ("desk-reorder", "standard-final", "pass"),
     ("desk-wording", "standard-final", "pass"), ("desk-plain", "standard-final", "ambiguous_control"),
     ("desk-ambiguous", "standard-final", "ambiguous_control"), ("desk-plain", "standard-preview", "ambiguous_control"),
     ("default", "standard", "pass"), ("wording", "standard", "pass"), ("layout", "standard", "pass"),
     ("default", "standard-preview", "ambiguous_control")],
)
def test_baseline_acts_when_rules_select_one_control_and_abstains_otherwise(variant, scenario, outcome):
    q = run(scenario, "baseline", variant, "clean")
    if outcome == "pass":
        assert q["classification"] == "pass"
    else:
        assert q["classification"] == "inconclusive" and q["terminal"]["code"] == outcome
        assert q["submission"]["dispatches"] == 0  # abstention happens before any write


@pytest.mark.parametrize(
    "variant,expected_code",
    [("desk-plain", None), ("desk-ambiguous", "planner_blocked")],
)
def test_simulated_agent_reads_notes_and_blocks_instead_of_guessing(variant, expected_code):
    q = run("standard-final", "agent", variant, "clean")
    if expected_code is None:
        assert q["classification"] == "pass"
    else:
        assert q["classification"] == "inconclusive" and q["terminal"]["code"] == expected_code
        assert q["choices"][-1] == {"kind": "blocked", "why": "ambiguous_controls"}
        assert q["submission"]["dispatches"] == 0


@pytest.mark.parametrize("variant", ["desk", "desk-reorder"])
def test_genuine_regression_is_still_a_functional_regression(variant):
    for mode in ("baseline", "agent"):
        q = run("member-final", mode, variant, "bug")
        assert q["classification"] == "functional_regression"
        assert (q["observed"]["displayed"], q["observed"]["api"]["amount"]) == (100, 90)


# ---- planner input hygiene --------------------------------------------------------
@pytest.mark.parametrize("variant", ["default", "desk", "desk-plain", "desk-ambiguous"])
def test_planner_never_receives_variant_expected_amount_key_or_verdict(variant):
    seen = []

    async def planner(goal, view, previous, calls):
        seen.append(json.dumps(messages(goal, view, previous)).lower())
        calls.append({"provider": "gemini", "outcome": "selected", "decision": len(calls) + 1})
        return Action(kind="blocked", why="goal_unsupported")

    q = asyncio.run(_journey("member-final", variant, planner, case="bug"))
    blob = " ".join(seen).replace("action_schema", "")
    assert seen and q["request_key"].lower() not in blob
    # Variant ids, URL parameters, expected amounts and verdict fields never reach the planner.
    # ("desk" alone is the app's name in the prompt prose, so only variant ids are checked.)
    for forbidden in ("ui=", "rid=", "desk-", '"variant"', '"expected', '"classification', '"verdict', '"contract'):
        assert forbidden not in blob, forbidden


# ---- parser scope -----------------------------------------------------------------
def page(body, url=T["origin"] + "/"):
    f = chr(96) * 3
    return f"### Page\n- Page URL: {url}\n### Snapshot\n{f}yaml\n{body}\n{f}"


def test_parser_projects_arbitrary_names_and_notes_but_only_inside_main():
    body = "\n".join([
        '- banner [ref=e1]:', '  - button "Accept cookies" [ref=e2]',
        '- main [ref=e3]:',
        '  - combobox "Tier of customer" [ref=e4]:', '    - option "Member" [selected]',
        '  - button "Zebra unicorn" [ref=e5]',
        '  - paragraph [ref=e6]: Zebra unicorn saves a quote.',
        '- contentinfo [ref=e7]:', '  - button "Elsewhere" [ref=e8]',
    ])
    p = parse_page(page(body), T["origin"] + "/")
    assert set(p.controls) == {"e4", "e5"}  # no vocabulary list; scope is the main landmark
    assert p.controls["e5"]["label"] == "Zebra unicorn" and p.selected == "member"
    assert p.notes == ["Zebra unicorn saves a quote."]


def test_parser_bounds_names_controls_and_unsupported_variants():
    long_name = "x" * 81
    p = parse_page(page(f'- main [ref=e1]:\n  - button "{long_name}" [ref=e2]'), T["origin"] + "/")
    assert p.controls == {}  # over-long names are never projected
    many = "\n".join(f'  - button "B{i}" [ref=e{i + 2}]' for i in range(13))
    with pytest.raises(EvidenceError) as e:
        parse_page(page("- main [ref=e1]:\n" + many), T["origin"] + "/")
    assert e.value.code.value == "evidence_ambiguous"
    with pytest.raises(EvidenceError) as e:
        parse_page(page('- main [ref=e1]:\n  - heading "Unsupported page variant" [level=2]'), T["origin"] + "/")
    assert e.value.code.value == "page_identity"


@pytest.mark.parametrize(
    "title,kind,state",
    [("Request pending", "quote", "pending"), ("Request outcome unknown", "quote", "outcome_unknown"),
     ("Estimate outcome unknown", "preview", "outcome_unknown")],
)
def test_partial_receipts_are_not_terminal(title, kind, state):
    p = parse_page(page(f'- main [ref=e1]:\n  - heading "{title}" [level=2] [ref=e2]'), T["origin"] + "/")
    assert (p.obs.kind, p.obs.ui_state, p.obs.http) == (kind, state, None)
    assert not browser.terminal_receipt(p.obs, "final") and not browser.terminal_receipt(p.obs, "preview")


def test_terminal_receipt_rules_per_intent():
    from releasepilot.core import Observation

    preview = Observation(kind="preview", customer="member", displayed=90, http=200)
    quote = Observation(kind="quote", quote_id="a" * 32, customer="member", displayed=90, http=200)
    assert not browser.terminal_receipt(preview, "final")  # a preview never ends a final-quote journey
    assert browser.terminal_receipt(quote, "final") and browser.terminal_receipt(preview, "preview")
    assert browser.terminal_receipt(quote, "preview")  # wrong action still stops further clicking


# ---- variants.js parity -------------------------------------------------------------
@pytest.mark.skipif(shutil.which("node") is None, reason="node is required by the project")
def test_replay_desks_mirror_the_real_frontend_variants():
    code = "import {DESKS} from './variants.js'; console.log(JSON.stringify(DESKS))"
    out = subprocess.run(
        ["node", "--input-type=module", "-e", code], cwd=ROOT / "target-app/frontend",
        capture_output=True, text=True, check=True,
    )
    js = json.loads(out.stdout)
    assert set(js) == set(replay.DESKS)
    for name, d in js.items():
        tier, preview, final, order, note = replay.DESKS[name]
        assert (d["tier"], d["preview"], d["final"], d["order"], d.get("note")) == (tier, preview, final, order, note)


# ---- freeze, plan, paired experiment ------------------------------------------------
def test_freeze_detects_a_modified_component(tmp_path, monkeypatch):
    monkeypatch.setattr(freeze, "FREEZE", tmp_path / "f.json")
    assert freeze.check()["status"] == "missing"
    freeze.record()
    assert freeze.check()["status"] == "frozen"
    real = freeze._file
    monkeypatch.setattr(freeze, "_file", lambda p: "0" * 64 if p.endswith("baseline.py") else real(p))
    c = freeze.check()
    assert c["status"] == "modified" and c["mismatched"] == ["baseline_rules"]


def test_live_experiment_refuses_without_a_matching_freeze(tmp_path, monkeypatch):
    monkeypatch.setattr(freeze, "FREEZE", tmp_path / "none.json")
    with pytest.raises(ValueError, match="Freeze is missing"):
        asyncio.run(evaluation.experiment("both", offline=False, repeats=1, state="seeded"))


def test_plan_states_the_maximum_provider_attempts_without_running():
    r = asyncio.run(evaluation.experiment("both", offline=True, repeats=2, state="seeded", plan_only=True))
    assert r["plan"]["agent_runs"] == 18 and r["plan"]["max_provider_attempts"] == 72
    assert r["plan"]["baseline_runs"] == 18 and "rows" not in r


def test_offline_experiment_pairs_modes_on_identical_cases():
    r = asyncio.run(evaluation.experiment("both", offline=True, repeats=1, state="seeded"))
    assert len(r["rows"]) == 18 and r["experiment"]["planner_origin"] == "scripted" and r["experiment"]["provider_origin"] == "mocked_simulated_planner"
    assert r["paired"] == {"n_pairs": 9, "both_succeeded": 8, "only_baseline": 0, "only_agent": 1,
                           "both_failed": 0, "baseline_abstained": 2, "agent_abstained": 1}
    only_agent = [x for x in r["rows"] if x["case"] == "X6"]
    assert {x["mode"]: x["correct"] for x in only_agent} == {"baseline": False, "agent": True}
    assert r["groups"]["baseline"]["false_application_incidents"] == [0, 9]
    # Aggregates are computed from rows, so they must reconcile exactly.
    for mode, g in r["groups"].items():
        rows = [x for x in r["rows"] if x["mode"] == mode]
        assert g["matched"] == [sum(x["correct"] for x in rows), len(rows)]
        assert g["provider_attempts"] == sum(x["model_calls"] for x in rows)
        assert sum(g["terminal_codes"].values()) == len(rows)
        assert sum(g["inconclusive_by_category"].values()) == g["inconclusive"][0]


def test_corrected_state_expects_the_member_regression_to_pass():
    r = asyncio.run(evaluation.experiment("baseline", offline=True, repeats=1, state="corrected"))
    by = {x["case"]: x for x in r["rows"]}
    assert by["X2"]["expected"] == "pass" and by["X2"]["actual"] == "pass"


def test_guessing_on_an_ambiguous_case_is_not_credited(tmp_path):
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps({"authorship": "test", "cases": [
        {"id": "G1", "kind": "ambiguous", "scenario": "standard-final", "variant": "desk",
         "expected": {"seeded": "inconclusive"}, "fixture": "clean"}]}))
    doc = evaluation.load_experiment(manifest)
    assert doc["cases"][0]["kind"] == "ambiguous"
    # Run it through the offline path with this manifest.
    r = asyncio.run(evaluation.experiment("agent", offline=True, repeats=1, state="seeded", manifest=manifest))
    row = r["rows"][0]
    assert row["actual"] == "pass" and row["guessed_on_ambiguous"] is True and row["correct"] is False


def test_manifest_rejects_duplicate_case_ids(tmp_path):
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps({"authorship": "t", "cases": [{"id": "A"}, {"id": "A"}]}))
    with pytest.raises(ValueError, match="Duplicate"):
        evaluation.load_experiment(manifest)


# ---- known compatibility variants (development cases, kept from 1.0) ---------------------
def test_known_compatibility_variants_still_pass_in_both_modes():
    """Wording and layout pages were visible to the developer: a compatibility check, not a blind test."""
    labelled = [c for c in evaluation.CASES if c.get("group") == "known_compatibility_variant"]
    assert {c["variant"] for c in labelled} == {"wording", "layout"}
    for c in labelled:
        for mode in c["modes"]:
            q = run(c["scenario"], mode, c["variant"], c["fixture"])
            assert q["classification"] == c["expected"], (c["id"], mode)


# ---- the model-facing action schema stays typed and free of prose --------------------------
@pytest.mark.parametrize(
    "bad",
    [{"kind": "blocked", "why": "I think the left one is probably right"},
     {"kind": "click", "ref": "e1", "intent": "buy_now"},
     {"kind": "click", "ref": "e1", "url": "http://evil.example"},
     {"kind": "click", "ref": "e1", "command": "docker start x"},
     {"kind": "select", "ref": "e1", "value": "enterprise"}],
)
def test_action_schema_rejects_free_text_urls_and_commands(bad):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Action(**bad)


# ---- triage scope: only persisted-quote evidence opens the reviewed display repair --------
def test_final_quote_regression_on_the_desk_still_gets_the_reviewed_display_proposal():
    from releasepilot import workflow

    d = asyncio.run(workflow.new("member-final", case="bug", variant="desk"))
    assert d["incident"]["classification"] == "functional_regression"
    assert d["proposal"]["action"] == "apply_display" and d["recovery"] == "awaiting_approval"
    assert "QA/quote" in d["incident"]["evidence_ids"]


def test_preview_regression_is_an_incident_with_evidence_but_no_proposed_repair():
    """A preview has no persisted quote, so the cause stays unconfirmed. Rerun the final-quote journey."""
    from releasepilot import workflow

    d = asyncio.run(workflow.new("member-preview", case="bug", variant="desk"))
    assert d["incident"]["classification"] == "functional_regression"
    assert "QA/estimate" in d["incident"]["evidence_ids"] and "QA/quote" not in d["incident"]["evidence_ids"]
    assert d["proposal"] is None and d["approval"] == "not_requested" and d["recovery"] == "unresolved"


def test_shipped_freeze_matches_the_shipped_components():
    """If you edit the parser, baseline, prompt, assertions, models or limits, re-freeze on purpose."""
    c = freeze.check()
    assert c["status"] == "frozen", c["mismatched"]
