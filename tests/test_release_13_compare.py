"""1.3 P0.4: offline report comparison. Fixtures are REAL offline reports from evaluation.experiment
(scripted planner, replay transport: plumbing, not hosted-model evidence); mutated copies prove each guard."""
import asyncio
import copy
import json
import os
import statistics
import subprocess
import sys
from pathlib import Path

import pytest

from releasepilot import evaluation, reportcompare as rc
from releasepilot.core import ROOT

pytestmark = pytest.mark.filterwarnings("ignore")


@pytest.fixture(scope="module")
def report():
    return asyncio.run(evaluation.experiment("all", offline=True, repeats=1, state="seeded"))


def write(tmp_path, name, doc):
    p = tmp_path / name
    p.write_text(json.dumps(doc))
    return p


def reissue(doc):
    """A second file from the same report: fresh run ids (a re-run), repeat counters restarting at 1."""
    d = copy.deepcopy(doc)
    for i, r in enumerate(d["rows"]):
        r["run"] = f"{i:08d}-0000-4000-8000-{abs(hash(r['case'] + r['mode'])) % 10**12:012d}"
    return d


def codes(res):
    return {(f["severity"], f["code"]) for f in res["findings"]}


def test_a_clean_offline_report_compares_without_findings_and_matches_the_evaluators_own_totals(tmp_path, report):
    res = rc.compare([write(tmp_path, "a.json", report)])
    assert res["errors"] == 0 and len(res["sets"]) == 1
    (group,) = [g for g in res["sets"][0]["groups"].values()][:1]
    for mode, m in group["modes"].items():
        own = report["groups"][mode]
        assert m["matched"] == own["matched"] and m["provider_attempts"] == own["provider_attempts"] and m["tokens"] == own["tokens"]
        rows = [r for r in report["rows"] if r["mode"] == mode]
        assert m["elapsed_s_median_pooled"] == round(statistics.median(r["elapsed_s"] for r in rows), 3)
        assert m["provider_request_count"] == "unknown"  # never invented
    base = evaluation.pairs(report["rows"], "agent")
    mine = group["paired"]["baseline_vs_agent"]
    assert mine["n_pairs"] == base["n_pairs"] and mine.get("only_agent", 0) == base["only_agent"] and mine.get("both_correct", 0) == base["both_succeeded"]


def test_medians_are_pooled_from_rows_never_averaged_from_per_file_medians(tmp_path, report):
    a, b = copy.deepcopy(report), reissue(report)
    for r in b["rows"]:
        r["elapsed_s"] = r["elapsed_s"] * 10 + 7  # a slow second file
    res = rc.compare([write(tmp_path, "a.json", a), write(tmp_path, "b.json", b)])
    m = list(res["sets"][0]["groups"].values())[0]["modes"]["baseline"]
    pooled = [r["elapsed_s"] for r in a["rows"] + b["rows"] if r["mode"] == "baseline"]
    averaged = (statistics.median(r["elapsed_s"] for r in a["rows"] if r["mode"] == "baseline")
                + statistics.median(r["elapsed_s"] for r in b["rows"] if r["mode"] == "baseline")) / 2
    assert m["elapsed_s_median_pooled"] == round(statistics.median(pooled), 3) != round(averaged, 3)


def test_repeat_counters_restart_per_file_so_pairing_is_per_source(tmp_path, report):
    a, b = copy.deepcopy(report), reissue(report)
    res = rc.compare([write(tmp_path, "a.json", a), write(tmp_path, "b.json", b)])
    g = list(res["sets"][0]["groups"].values())[0]
    n_cases = len({r["case"] for r in report["rows"]})
    assert g["paired"]["baseline_vs_agent"]["n_pairs"] == 2 * n_cases  # not collapsed into one repeat-1 bucket
    assert [s["repeats"] for s in res["sets"][0]["sources"]] == [[1], [1]] and res["errors"] == 0


def test_duplicate_run_ids_incomplete_rows_and_unreadable_files_are_errors(tmp_path, report):
    a = write(tmp_path, "a.json", report)
    res = rc.compare([a, write(tmp_path, "copy.json", report)])
    assert ("error", "duplicate_run_id") in codes(res) and res["errors"] > 0
    broken = copy.deepcopy(report)
    del broken["rows"][3]["model"]
    broken["rows"][4]["mode"] = "wizard"
    res = rc.compare([write(tmp_path, "broken.json", broken)])
    assert sum(f["code"] == "incomplete_row" for f in res["findings"]) == 2
    assert len(res["sets"][0]["sources"][0]["repeats"]) and res["sets"][0]["sources"][0]["rows"] == len(report["rows"]) - 2
    (tmp_path / "junk.json").write_text("{nope")
    (tmp_path / "wrong.json").write_text(json.dumps({"rows": []}))
    old = {**copy.deepcopy(report), "manifest_version": 1}
    res = rc.compare([tmp_path / "junk.json", tmp_path / "wrong.json", write(tmp_path, "old.json", old), tmp_path / "missing.json"])
    assert {f["code"] for f in res["findings"]} == {"unreadable", "schema"} and res["valid_sources"] == 0


def test_an_unfrozen_report_is_an_error_unless_explicitly_allowed(tmp_path, report):
    doc = copy.deepcopy(report)
    doc["experiment"]["freeze"] = {**doc["experiment"]["freeze"], "status": "modified", "mismatched": ["parser"]}
    p = write(tmp_path, "u.json", doc)
    assert ("error", "unfrozen") in codes(rc.compare([p]))
    assert ("warning", "unfrozen") in codes(rc.compare([p], allow_unfrozen=True))
    nofreeze = copy.deepcopy(report); nofreeze["experiment"].pop("freeze")
    assert ("error", "freeze") in codes(rc.compare([write(tmp_path, "n.json", nofreeze)]))


def test_a_report_from_different_frozen_code_is_flagged_not_hidden(tmp_path, report):
    doc = copy.deepcopy(report)
    doc["experiment"]["freeze"]["components"]["parser"] = "0" * 64
    res = rc.compare([write(tmp_path, "d.json", doc)])
    assert ("warning", "freeze_differs_from_checkout") in codes(res)
    assert "parser" in [f for f in res["findings"] if f["code"] == "freeze_differs_from_checkout"][0]["detail"]


@pytest.mark.parametrize("mutate", ["release", "help_notes", "state", "planner", "suite", "contract"])
def test_incompatible_evidence_is_never_pooled(tmp_path, report, mutate):
    a, b = copy.deepcopy(report), reissue(report)
    if mutate == "release":
        for r in b["rows"]: r["release"] = "f" * 64
    if mutate == "help_notes":
        for r in b["rows"]: r["help_notes"] = False
        b["experiment"]["help_notes"] = False
    if mutate == "state": b["experiment"]["state"] = "corrected"
    if mutate == "planner": b["experiment"]["planner_origin"] = "hosted"
    if mutate == "suite": b["suite"] = "experiment"
    if mutate == "contract":
        for r in b["rows"]: r["action_contract"] = "rp.action.v3"
    res = rc.compare([write(tmp_path, "a.json", a), write(tmp_path, "b.json", b)])
    assert len(res["sets"]) == 2 and ("warning", "incompatible_sets") in codes(res)
    assert all(s["groups"][g]["runs"] == len(report["rows"]) for s in res["sets"] for g in s["groups"])


def test_case_groups_are_reported_separately_and_labelled_by_authorship(tmp_path, report):
    doc = copy.deepcopy(report)
    for r in doc["rows"][:6]:
        r["group"] = "operator_heldout"
    res = rc.compare([write(tmp_path, "g.json", doc)])
    groups = res["sets"][0]["groups"]
    assert set(groups) == {"developer_authored", "operator_heldout"} and groups["operator_heldout"]["runs"] == 6
    assert "not blind" in groups["developer_authored"]["authorship"]


def test_missing_pairs_are_listed_not_filled(tmp_path, report):
    doc = copy.deepcopy(report)
    gone = doc["rows"].pop(next(i for i, r in enumerate(doc["rows"]) if r["mode"] == "agent" and r["case"] == "X2"))
    res = rc.compare([write(tmp_path, "m.json", doc)])
    g = list(res["sets"][0]["groups"].values())[0]
    assert g["missing_pairs"] == [{"source": "1:m.json", "case": "X2", "repeat": gone["repeat"], "missing_modes": ["agent"]}]
    assert ("warning", "missing_pairs") in codes(res) and g["runs"] == len(report["rows"]) - 1


def test_partial_token_coverage_and_failed_runs_are_preserved(tmp_path, report):
    doc = copy.deepcopy(report)
    for r in doc["rows"]:  # the scripted offline planner reports no usage; give every agent row synthetic usage first
        if r["mode"] == "agent":
            r["tokens"] = 10
            r["model"]["reported_tokens"] = {"input": 6, "output": 4, "total": 10, "attempts_without_usage": 0}
    agent = next(r for r in doc["rows"] if r["mode"] == "agent" and r["model_calls"])
    agent["tokens"] = None
    agent["model"]["reported_tokens"] = {"input": None, "output": None, "total": None, "attempts_without_usage": agent["model_calls"]}
    agent["correct"], agent["actual"], agent["terminal_category"] = False, "inconclusive", "provider"
    res = rc.compare([write(tmp_path, "p.json", doc)])
    m = list(res["sets"][0]["groups"].values())[0]["modes"]["agent"]
    assert m["tokens"]["runs_with_complete_usage"][0] == m["tokens"]["runs_with_complete_usage"][1] - 1
    assert m["tokens"]["attempts_without_usage"] >= 1 and m["provider_failures"].get("provider") == 1
    assert m["matched"][0] == m["matched"][1] - 1, "a failed run stays in the denominator"


def test_markdown_and_json_are_sanitized_and_the_cli_never_overwrites(tmp_path, report):
    a = write(tmp_path, "a.json", report)
    env = {**os.environ}
    args = [sys.executable, "-m", "releasepilot.cli", "eval-compare", str(a), "--json", str(tmp_path / "o.json"), "--markdown", str(tmp_path / "o.md")]
    p = subprocess.run(args, capture_output=True, text=True, cwd=ROOT, env=env, timeout=120)
    assert p.returncode == 0, p.stderr
    text = (tmp_path / "o.json").read_text() + (tmp_path / "o.md").read_text()
    assert str(tmp_path) not in text and "/home/" not in text and "digital signature" in text
    again = subprocess.run(args, capture_output=True, text=True, cwd=ROOT, env=env, timeout=120)
    assert again.returncode == 2 and "FileExistsError" in again.stderr
    bad = write(tmp_path, "bad.json", {**report, "manifest_version": 1})
    q = subprocess.run([sys.executable, "-m", "releasepilot.cli", "eval-compare", str(bad)], capture_output=True, text=True, cwd=ROOT, timeout=120)
    assert q.returncode == rc.EXIT_FINDINGS == 5


def test_no_benchmark_numbers_are_hardcoded_in_the_implementation():
    text = (ROOT / "releasepilot/reportcompare.py").read_text()
    for needle in ("19737", "2625", "115.283", "178.540", "127.212", "87.5", "86.7"):
        assert needle not in text


@pytest.mark.skipif(not os.environ.get("RP_EVIDENCE_DIR"), reason="private 1.2 evidence is not distributed; set RP_EVIDENCE_DIR")
def test_the_private_1_2_evidence_reproduces_the_reviewed_table():
    d = Path(os.environ["RP_EVIDENCE_DIR"])
    res = rc.compare([d / "experiment-all-repeat-1.json", d / "experiment-all-repeat-2.json"])
    assert res["errors"] == 0 and len(res["sets"]) == 1
    m = res["sets"][0]["groups"]["developer_authored"]["modes"]
    got = {k: (m[k]["matched"], m[k]["business_accuracy"], m[k]["provider_attempts"], m[k]["tokens"]["reported_total"], m[k]["elapsed_s"]) for k in m}
    assert got == {"baseline": ([21, 24], [18, 21], 0, 0, 115.283), "agent": ([24, 24], [21, 21], 48, 19737, 178.54),
                   "assisted": ([24, 24], [21, 21], 6, 2625, 127.212)}
    assert 1 - 6 / 48 == 0.875 and round((1 - 2625 / 19737) * 100, 1) == 86.7


@pytest.mark.parametrize("selected", ["eval/operator-heldout.json", None])
def test_manifest_without_selected_digest_is_never_pooled(tmp_path, report, selected):
    first = copy.deepcopy(report)
    first["experiment"]["manifest"] = selected
    second = reissue(first)
    res = rc.compare([write(tmp_path, "a.json", first), write(tmp_path, "b.json", second)])
    assert ("warning", "manifest_identity_unknown") in codes(res)
    assert len(res["sets"]) == 2


@pytest.mark.parametrize("field", ["planner_finished", "total", "attempts_without_usage"])
def test_incomplete_agent_row_does_not_abort_other_reports(tmp_path, report, field):
    broken = reissue(report)
    row = next(r for r in broken["rows"] if r["mode"] == "agent")
    if field == "planner_finished":
        del row[field]
    else:
        del row["model"]["reported_tokens"][field]
    broken["rows"] = [row]
    res = rc.compare([write(tmp_path, "bad.json", broken), write(tmp_path, "good.json", report)])
    assert ("error", "incomplete_row") in codes(res)
    assert res["valid_sources"] == 1
    assert len(res["sets"]) == 1
    assert rc.markdown(res)
