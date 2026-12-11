"""P1-B: typed codes, attempt accounting, retry ownership, reconciling aggregates."""
import asyncio
import json
import warnings
from types import SimpleNamespace as NS
import pytest
from releasepilot.contract import Pick
from releasepilot import evaluation, model, reasons, replay
from releasepilot.accessibility import EvidenceError
from releasepilot.core import Action, L, ROOT
from releasepilot.reasons import Reason


# ---- retry ownership --------------------------------------------------------------
def test_sdk_retries_are_disabled_so_one_attempt_is_one_dispatch(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("GROQ_API_KEY", "k")
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # construction must not warn
        gemini, groq = model.client("gemini"), model.client("groq")
    # langchain-google-genai: max_retries is the TOTAL attempts, so 1 means a single request
    # (stop_after_attempt(1) in the pinned SDK). 0 would re-enable the SDK default of five.
    assert gemini.max_retries == 1 and groq.max_retries == 0
    assert model.SDK_MAX_RETRIES == {"gemini": 1, "groq": 0}


def test_fixed_sampling_gemini_is_built_without_a_discarded_temperature(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    from releasepilot.core import CFG

    configured = CFG["models"]["gemini"]
    if configured.startswith("gemini-3"):
        assert model._gemini_sampling(configured) == {}
        assert model.client("gemini").temperature is None
    assert model._gemini_sampling("gemini-2.0-flash") == {"temperature": 0}  # honored elsewhere: kept


# ---- decide(): attempts, decisions, tokens, codes ---------------------------------------
class Fake:
    def __init__(self, outcome):
        self.outcome = outcome

    def with_structured_output(self, *a, **k):
        return self

    async def ainvoke(self, messages):
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def factory(table):
    return lambda name: Fake(table[name])


def ok(usage):
    return {"parsed": Pick(choice="inspect", effect="none", reason="none"), "raw": NS(usage_metadata=usage)}


def decide(table, calls=None, enabled=("gemini", "groq")):
    calls = [] if calls is None else calls
    action = asyncio.run(model.decide("goal", {}, "p", calls, factory(table), list(enabled)))
    return action, calls


def test_fallback_records_per_provider_attempts_in_one_decision():
    _, calls = decide({"gemini": TimeoutError(), "groq": ok({"input_tokens": 7, "output_tokens": 3, "total_tokens": 10})})
    assert [(c["provider"], c["outcome"], c["decision"]) for c in calls] == [("gemini", "TimeoutError", 1), ("groq", "selected", 1)]
    assert calls[0]["reason_code"] == "provider_timeout" and calls[1]["reason_code"] is None
    assert (calls[1]["input_tokens"], calls[1]["output_tokens"], calls[1]["total_tokens"]) == (7, 3, 10)
    stats = evaluation.model_stats(calls)
    assert stats["logical_decisions"] == 1 and stats["provider_attempts"] == 2 and stats["fallback_attempts"] == 1
    assert stats["provider_requests"] is None  # never inferred from attempts


def test_unknown_tokens_stay_unknown_and_are_not_summed_as_zero():
    _, calls = decide({"gemini": ok(None)})
    assert calls[0]["tokens"] is None and calls[0]["total_tokens"] is None
    stats = evaluation.model_stats(calls)
    assert stats["reported_tokens"] == {"input": None, "output": None, "total": None, "attempts_without_usage": 1}
    _, mixed = decide({"gemini": ok({"input_tokens": 5, "output_tokens": 1, "total_tokens": 6})})
    mixed += calls
    assert evaluation.model_stats(mixed)["reported_tokens"]["attempts_without_usage"] == 1


@pytest.mark.parametrize(
    "error,code",
    [(TimeoutError(), "provider_timeout"), (ConnectionError(), "provider_unavailable"),
     (type("ReadTimeout", (Exception,), {})(), "provider_timeout")],
)
def test_provider_failures_get_typed_codes(error, code):
    with pytest.raises(EvidenceError) as e:
        decide({"gemini": error}, enabled=("gemini",))
    assert str(e.value) == "model_providers_unavailable" and e.value.code.value == code


def test_invalid_planner_output_is_not_blamed_on_the_provider():
    with pytest.raises(EvidenceError):
        decide({"gemini": {"parsed": None, "raw": NS(usage_metadata=None)}}, enabled=("gemini",))
    calls = []
    with pytest.raises(EvidenceError):
        asyncio.run(model.decide("g", {}, "p", calls, factory({"gemini": {"parsed": None, "raw": None}}), ["gemini"]))
    # 1.2: nothing parsed and nothing came back is its own code, not a generic invalid action.
    assert calls[0]["reason_code"] == "provider_missing_output"
    calls = []
    bad = {"parsed": None, "raw": NS(usage_metadata=None, content='{"choice": 3}', tool_calls=[]), "parsing_error": ValueError()}
    with pytest.raises(EvidenceError) as e:
        asyncio.run(model.decide("g", {}, "p", calls, factory({"gemini": bad}), ["gemini"]))
    assert calls[0]["reason_code"] == "provider_schema_invalid" and e.value.code.value == "provider_schema_invalid"


def test_attempt_budget_exhaustion_is_its_own_code():
    full = [{"provider": "gemini", "outcome": "selected", "decision": i + 1} for i in range(L["model_calls"])]
    with pytest.raises(EvidenceError) as e:
        decide({"gemini": ok(None)}, calls=full)
    assert str(e.value) == "model_call_limit" and e.value.code == Reason.PLANNER_BUDGET_EXHAUSTED


# ---- every run has one well-defined terminal reason ------------------------------------
FIXTURES = [("standard", "clean"), ("member", "bug"), ("member", "wrong"), ("standard", "failed"),
            ("standard", "offline"), ("standard", "lost_reply"), ("standard", "lost_commit"),
            ("standard", "receipt_missing"), ("standard", "outcome_unknown")]


@pytest.mark.parametrize("mode", ["baseline", "agent"])
@pytest.mark.parametrize("scenario,case", FIXTURES)
def test_every_run_has_exactly_one_typed_terminal_reason(scenario, case, mode):
    q = asyncio.run(replay.run(scenario, mode, "default", case))
    t = q["terminal"]
    assert Reason(t["code"]) and t["category"] == reasons.category(t["code"]) != "unclassified"
    assert (t["category"] == "conclusive") == (q["classification"] != "inconclusive")
    assert q["reason_code"] == t["code"] and q["reason"]  # human message kept next to the code
    if t["cause"]:
        assert Reason(t["cause"])


def test_browser_failures_are_typed_not_matched_by_string():
    q = asyncio.run(replay.run("standard", "baseline", "default", "offline"))
    assert q["terminal"]["code"] == "browser_tool_timeout" and q["terminal"]["category"] == "browser"
    assert q["reason"] == "TimeoutError"  # 1.0 string preserved for compatibility


def test_all_codes_have_a_category():
    assert {r for r in Reason} == set(reasons.CATEGORY)


# ---- aggregates reconcile to rows; historical JSON still renders ------------------------
@pytest.fixture(scope="module")
def offline():
    import os, tempfile

    os.environ["RP_STATE"] = tempfile.mkdtemp()
    return asyncio.run(evaluation.evaluate("offline", "both"))


def test_offline_suite_matches_every_expected_outcome(offline):
    assert all(r["correct"] for r in offline["rows"]), [r["case"] for r in offline["rows"] if not r["correct"]]
    assert offline["manifest_version"] == 2


def test_aggregates_reconcile_to_per_case_rows(offline):
    for mode, g in offline["groups"].items():
        rows = [r for r in offline["rows"] if r["mode"] == mode]
        assert g["matched"] == [sum(r["correct"] for r in rows), len(rows)]
        assert g["inconclusive"][0] == sum(r["actual"] == "inconclusive" for r in rows)
        assert sum(g["inconclusive_by_category"].values()) == g["inconclusive"][0]
        assert sum(g["terminal_codes"].values()) == len(rows)
        assert g["browser_steps"] == sum(r["browser_steps"] for r in rows)
        assert g["provider_attempts"] == sum(r["model_calls"] for r in rows)


def test_baseline_tokens_are_zero_but_mocked_agent_tokens_are_unknown(offline):
    base = [r for r in offline["rows"] if r["mode"] == "baseline"]
    agent = [r for r in offline["rows"] if r["mode"] == "agent" and r["model_calls"]]
    assert all(r["tokens"] == 0 and r["model_calls"] == 0 for r in base)  # no model, truthfully zero
    assert agent and all(r["tokens"] is None for r in agent)  # attempts happened, usage unreported


def test_new_cases_exercise_uncertainty_outcomes(offline):
    got = {(r["case"], r["mode"]): r for r in offline["rows"]}
    assert got[("L1", "agent")]["actual"] == "pass" and got[("L3", "baseline")]["actual"] == "inconclusive"
    assert got[("L3", "baseline")]["terminal_code"] == "submission_persisted_unverified"
    assert got[("C5", "baseline")]["recovery"] == "verification_inconclusive"
    assert got[("C6", "agent")]["recovery"] == "succeeded"
    assert got[("C8", "baseline")]["recovery"] == "remediation_unconfirmed"
    assert got[("C9", "baseline")]["recovery"] == "not_executed"


EVIDENCE = {
    "01-clean.json": "fcd680d6443b9c9dee641ee5280ac051dad3ef7dce412577f0aee46f2726c5c4",
    "02-pricing-recovery.json": "d5ef71d0d55009f53d77e41e274c0f29a2f90cfd94d559988fa630c913c0880c",
    "03-rejected-recovery.json": "f5acaf04242fb4ec168a8c7e23d7c10e859e79dd7e4d78629977b35b466b5a4a",
    "04-approved-recovery.json": "c5e605efc993c215b51adb9f250a2dc48c37dfd5f6ce10aaa383347e1373cf39",
    "agent-miss-A1-f31f5068-9481-47c0-8bf4-4040a1f138eb.json": "a6a212b1bfa174d9e6be4c6e407d8abb62645fb9ac783a004024472b5fd56953",
    "display.diff": "6713c1e5a1432747dfa198e8b45a08a2e15c77c706ce12f91ff0518695e76f11",
    "eval-offline-both.json": "1771b8001b2b075005745b96e19654a864bbae870815849c1eaeb9d8117902fd",
    "eval-seeded-baseline.json": "0b9350b8ffe0887db17ab653f3038045bb5c7f4573ff24cde7649f627df6841e",
    "hosted-after-receipt-fix.json": "aa874ae14475d275a186d077b1f7b72ab834c25336b541bd741c54d2970499fd",
    "hosted-before-receipt-fix.json": "fda5d9e3b401137255aed05cdedd8ed034107122a54029bd01a05da69192319e",
}


def test_historical_wsl_evidence_is_byte_identical_to_the_received_archive():
    import hashlib

    folder = ROOT / "docs/wsl-evidence"
    assert {p.name for p in folder.iterdir()} == set(EVIDENCE)
    for name, digest in EVIDENCE.items():
        assert hashlib.sha256((folder / name).read_bytes()).hexdigest() == digest, name


@pytest.mark.parametrize("name", ["eval-offline-both", "eval-seeded-baseline", "hosted-before-receipt-fix", "hosted-after-receipt-fix"])
def test_historical_eval_files_render(name):
    from releasepilot import render

    doc = json.loads((ROOT / f"docs/wsl-evidence/{name}.json").read_text())
    text = "\n".join(render.eval_lines(doc))
    assert "1.0 format" in text and "browser_or_provider_failures" in text


def test_archived_model_call_limit_miss_is_typed_as_budget_without_rewriting_the_file():
    from releasepilot import render

    doc = json.loads((ROOT / "docs/wsl-evidence/hosted-before-receipt-fix.json").read_text())
    text = "\n".join(render.eval_lines(doc))
    assert "'budget': 1" in text  # derived view: the miss is now visible as budget exhaustion
    assert doc["groups"]["agent"]["browser_or_provider_failures"][0] == 0  # file itself untouched


@pytest.mark.parametrize("name", ["01-clean", "02-pricing-recovery", "03-rejected-recovery", "04-approved-recovery"])
def test_historical_run_reports_render_with_legacy_semantics_flagged(name):
    from releasepilot import render

    doc = json.loads((ROOT / f"docs/wsl-evidence/{name}.json").read_text())
    s = render.run_summary(doc)
    assert s["recovery_semantics"] == "legacy_1.0" and s["recovery"] == doc["recovery"]
    if name == "04-approved-recovery":
        assert s["remediation_outcome"] == "succeeded" and s["verification_outcome"] == "passed"
    if name == "02-pricing-recovery":
        assert s["readiness"] == "not_applicable" and s["remediation_outcome"] == "succeeded"
    if name == "03-rejected-recovery":
        assert s["verification_outcome"] is None and s["recovery"] == "rejected"


def test_group_token_totals_never_turn_unknown_into_zero(offline):
    base, agent = offline["groups"]["baseline"]["tokens"], offline["groups"]["agent"]["tokens"]
    assert base["reported_total"] == 0 and base["attempts_without_usage"] == 0  # no model, truthfully zero
    assert agent["reported_total"] is None and agent["attempts_without_usage"] > 0  # mocked: nothing reported
    mixed = evaluation.aggregate([
        {**r, "model": {**r["model"], "reported_tokens": {"input": 4, "output": 2, "total": 6, "attempts_without_usage": 1}}, "tokens": None}
        for r in offline["rows"] if r["mode"] == "agent" and r["model_calls"]
    ][:2])
    t = mixed["agent"]["tokens"]
    assert t["reported_total"] == 12 and t["attempts_without_usage"] == 2 and t["runs_with_complete_usage"] == [0, 2]
