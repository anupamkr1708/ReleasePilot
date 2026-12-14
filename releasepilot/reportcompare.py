"""Offline comparison of saved evaluation reports (1.3, P0.4). No network, no model, no target.

    releasepilot eval-compare REPORT.json [REPORT.json ...] [--json OUT] [--markdown OUT]

What it does, and refuses to do:

* It validates every file (schema, suite, frozen component hashes, manifest, target state, help-note
  setting, modes, planner origin, row completeness, duplicate run IDs) BEFORE interpreting a number.
* Evidence is partitioned into compatible *sets* (same suite, row origin, release, action contract,
  target state, help-note setting, planner origin, freeze components and manifest). Sets are reported
  separately and never pooled: offline replay, developer-authored live, operator-held-out cases and
  different releases do not blend. Case groups inside a set are reported separately too.
* Repeat counters restart in each file, so rows are paired by (source file, case, repeat) and every
  run ID must be unique across all inputs.
* Reuses `evaluation.aggregate` for the per-mode totals so the numbers match the evaluator's own
  report; medians are recomputed from POOLED row latencies (never an average of medians).
* Nothing is invented: unknown request counts stay unknown, partial token coverage is reported
  beside the total, zero-attempt paths report zero, failed runs and abstentions stay in the rows.
* Provenance is the SHA-256 of each file as supplied. It is not a digital signature.
"""
import hashlib
import json
import statistics
from collections import Counter, defaultdict
from pathlib import Path

from . import evaluation, freeze

SUITES = ("experiment", "experiment-offline")
MODES = ("baseline", "agent", "assisted")
ROW_REQUIRED = (
    "case", "group", "mode", "repeat", "run", "origin", "release", "action_contract", "help_notes", "expected", "actual",
    "correct", "business_comparable", "elapsed_s", "browser_steps", "business_actions", "model_calls", "model", "tokens",
    "false_incident", "abstained", "terminal_code", "terminal_category", "completion_path", "finish", "kind",
)
EXIT_FINDINGS = 5  # integrity errors were found; the report is still written


class Finding(dict):
    def __init__(self, severity, code, detail, source=None):
        super().__init__(severity=severity, code=code, detail=detail, source=source)


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _row_problems(row):
    if not isinstance(row, dict):
        return ["not an object"]
    missing = [k for k in ROW_REQUIRED if k not in row]
    bad = []
    if row.get("mode") not in MODES:
        bad.append(f"mode {row.get('mode')!r}")
    if not isinstance(row.get("repeat"), int) or isinstance(row.get("repeat"), bool):
        bad.append("repeat")
    if not isinstance(row.get("elapsed_s"), (int, float)):
        bad.append("elapsed_s")
    model = row.get("model")
    if not (isinstance(model, dict) and isinstance(model.get("reported_tokens"), dict)):
        bad.append("model.reported_tokens")
    else:
        usage = model["reported_tokens"]
        for field in ("total", "attempts_without_usage"):
            if field not in usage:
                bad.append(f"missing model.reported_tokens.{field}")
    if row.get("mode") == "agent" and type(row.get("planner_finished")) is not bool:
        bad.append("planner_finished")
    if not isinstance(row.get("model_calls"), int):
        bad.append("model_calls")
    return [f"missing {k}" for k in missing] + bad


def load(paths, *, allow_unfrozen=False, checkout_freeze=None, checkout_manifest=None):
    """Validate files. Returns (sources, findings). A source is {label, sha256, bytes, doc, rows, key}."""
    findings, sources, seen = [], [], defaultdict(list)
    checkout = checkout_freeze if checkout_freeze is not None else freeze.check()["components"]
    for n, path in enumerate(map(Path, paths), 1):
        label = f"{n}:{path.name}"
        try:
            raw = path.read_bytes()
            doc = json.loads(raw)
        except (OSError, ValueError) as exc:
            findings.append(Finding("error", "unreadable", f"{type(exc).__name__}", label))
            continue
        if not isinstance(doc, dict) or not isinstance(doc.get("rows"), list) or not isinstance(doc.get("experiment"), dict):
            findings.append(Finding("error", "schema", "not an experiment report (needs `rows` and `experiment`)", label))
            continue
        if doc.get("suite") not in SUITES:
            findings.append(Finding("error", "suite", f"suite {doc.get('suite')!r} is not an experiment suite", label))
            continue
        if doc.get("manifest_version") != 2:
            findings.append(Finding("error", "schema", f"manifest_version {doc.get('manifest_version')!r}; only 2 is comparable", label))
            continue
        exp = doc["experiment"]
        fz = exp.get("freeze") or {}
        comps = fz.get("components")
        if not isinstance(comps, dict):
            findings.append(Finding("error", "freeze", "no frozen component hashes recorded", label))
            continue
        if fz.get("status") != "frozen" or fz.get("mismatched") or exp.get("unfrozen_run"):
            sev = "warning" if allow_unfrozen else "error"
            findings.append(Finding(sev, "unfrozen", f"freeze status {fz.get('status')!r}, mismatched {fz.get('mismatched')}", label))
        if comps != {k: checkout.get(k) for k in comps} or set(comps) != set(checkout):
            diff = sorted(k for k in set(comps) | set(checkout) if comps.get(k) != checkout.get(k))
            findings.append(Finding("warning", "freeze_differs_from_checkout", f"components differ from this checkout: {diff}", label))
        if checkout_manifest is not None and comps.get("manifest") != checkout_manifest:
            findings.append(Finding("warning", "manifest_differs_from_checkout", "the recorded manifest hash is not this checkout's", label))
        rows, bad_rows = [], 0
        for i, row in enumerate(doc["rows"]):
            problems = _row_problems(row)
            if problems:
                bad_rows += 1
                findings.append(Finding("error", "incomplete_row", f"row {i}: {', '.join(problems)[:120]}", label))
                continue
            rows.append({**row, "_src": label})
            seen[row["run"]].append(label)
        if not rows:
            findings.append(Finding("error", "empty", "no complete rows", label))
            continue
        origins = {r["origin"] for r in rows}
        key = {
            "suite": doc["suite"], "origin": sorted(origins), "release": sorted({r["release"] for r in rows}),
            "action_contract": sorted({r["action_contract"] for r in rows}), "help_notes": sorted({bool(r["help_notes"]) for r in rows}),
            "state": exp.get("state"), "planner_origin": exp.get("planner_origin"), "freeze_components": comps,
            "model_providers": sorted({p for r in rows for p in ((r["model"] or {}).get("attempts_by_provider") or {})}),
        }
        # Version 1.3 freezes only the bundled file, even for --manifest.
        # A custom path (even the same path twice) cannot identify its contents.
        digest = comps.get("manifest")
        if (exp.get("manifest") != "eval/experiment.json" or not isinstance(digest, str)
                or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest)):
            key["unverified_manifest_source"] = n
            findings.append(Finding("warning", "manifest_identity_unknown",
                                    "Selected manifest has no verified digest. Comparing this file separately.", label))
        for k in ("origin", "release", "action_contract", "help_notes"):
            if len(key[k]) > 1:
                findings.append(Finding("error", "mixed_file", f"one file mixes several {k} values {key[k]}", label))
        if exp.get("state") not in ("seeded", "corrected"):
            findings.append(Finding("error", "target_state", f"target state {exp.get('state')!r} is not recorded", label))
        sources.append({"label": label, "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw), "doc": doc, "rows": rows,
                        "bad_rows": bad_rows, "key": key})
    for rid, where in seen.items():
        if len(where) > 1:
            findings.append(Finding("error", "duplicate_run_id", f"run id {rid[:8]}… appears {len(where)} times ({', '.join(where)})"))
    return sources, findings


def _partition(sources):
    sets = []
    for s in sources:
        blob = json.dumps(s["key"], sort_keys=True)
        for existing in sets:
            if existing["blob"] == blob:
                existing["sources"].append(s)
                break
        else:
            sets.append({"blob": blob, "key": s["key"], "sources": [s]})
    return sets


def _pair_stats(rows, a, b):
    """Paired wins/losses for modes a and b on identical (source, case, repeat)."""
    by = defaultdict(dict)
    for r in rows:
        by[(r["_src"], r["case"], r["repeat"])][r["mode"]] = r
    out = Counter()
    for modes in by.values():
        if a in modes and b in modes:
            x, y = modes[a]["correct"], modes[b]["correct"]
            out["both_correct" if x and y else f"only_{a}" if x else f"only_{b}" if y else "neither"] += 1
    return {"n_pairs": sum(out.values()), **{k: out[k] for k in sorted(out)}}


def _missing(rows):
    present, modes_in_file = defaultdict(set), defaultdict(set)
    for r in rows:
        present[(r["_src"], r["case"], r["repeat"])].add(r["mode"])
        modes_in_file[r["_src"]].add(r["mode"])
    return [
        {"source": k[0], "case": k[1], "repeat": k[2], "missing_modes": sorted(modes_in_file[k[0]] - v)}
        for k, v in sorted(present.items()) if modes_in_file[k[0]] - v
    ]


def _mode_block(rows):
    base = evaluation.aggregate(rows)
    out = {}
    for mode, g in base.items():
        batch = [r for r in rows if r["mode"] == mode]
        m = [r["model"] for r in batch]
        by_provider, fallback = Counter(), 0
        for x in m:
            by_provider.update(x.get("attempts_by_provider") or {})
            fallback += x.get("fallback_attempts") or 0
        ambiguous = [r for r in batch if r.get("kind") == "ambiguous"]
        out[mode] = {
            **g,
            "elapsed_s_median_pooled": round(statistics.median(r["elapsed_s"] for r in batch), 3),
            "business_actions_total": sum(r["business_actions"] for r in batch),
            "business_actions_on_ambiguous_cases": sum(r["business_actions"] for r in ambiguous),
            "provider_mix": dict(by_provider),
            "fallback_attempts": fallback,
            "guessed_on_ambiguous": sum(bool(r.get("guessed_on_ambiguous")) for r in batch),
            "provider_request_count": "unknown" if any(x.get("provider_requests") is None for x in m) else sum(x["provider_requests"] for x in m),
            "provider_failures": {k: v for k, v in g["inconclusive_by_category"].items() if k in ("provider", "browser", "budget")},
            "unsafe_guesses": sum(bool(r.get("guessed_on_ambiguous")) or r["terminal_code"] == "wrong_business_action" for r in batch),
        }
    return out


def _cases(rows):
    table = {}
    for case in sorted({r["case"] for r in rows}):
        table[case] = {}
        for mode in MODES:
            batch = [r for r in rows if r["case"] == case and r["mode"] == mode]
            if batch:
                table[case][mode] = {
                    "n": len(batch), "correct": sum(r["correct"] for r in batch), "expected": sorted({r["expected"] for r in batch}),
                    "actual": dict(Counter(r["actual"] for r in batch)), "attempts": sum(r["model_calls"] for r in batch),
                    "business_actions": sum(r["business_actions"] for r in batch),
                    "elapsed_s_median_pooled": round(statistics.median(r["elapsed_s"] for r in batch), 3),
                }
        if "baseline" in table[case]:
            for mode in ("agent", "assisted"):
                if mode in table[case]:
                    b, o = table[case]["baseline"], table[case][mode]
                    o["delta_vs_baseline"] = {"correct": o["correct"] - b["correct"], "attempts": o["attempts"] - b["attempts"]}
    return table


def compare(paths, *, allow_unfrozen=False, checkout_freeze=None, checkout_manifest=None):
    if checkout_manifest is None and checkout_freeze is None:
        checkout_manifest = freeze.components()["manifest"]
    sources, findings = load(paths, allow_unfrozen=allow_unfrozen, checkout_freeze=checkout_freeze, checkout_manifest=checkout_manifest)
    sets = _partition(sources)
    if len(sets) > 1:
        findings.append(Finding("warning", "incompatible_sets", f"{len(sets)} incompatible evidence sets are reported separately and never pooled"))
    result_sets = []
    for n, s in enumerate(sets, 1):
        rows = [r for src in s["sources"] for r in src["rows"]]
        groups = {}
        for g in sorted({r["group"] for r in rows}):
            gr = [r for r in rows if r["group"] == g]
            if g == "operator_heldout":
                note = "operator-supplied held-out cases"
            elif g == "known_compatibility_variant":
                note = "developer-seen compatibility variants"
            else:
                note = "developer-authored: visible while the parser, baseline and prompt were written; not blind"
            comparable = sorted({r["case"] for r in gr if r["business_comparable"]})
            pairs = {f"{a}_vs_{b}": _pair_stats(gr, a, b) for a, b in (("baseline", "agent"), ("baseline", "assisted"), ("agent", "assisted"))}
            groups[g] = {
                "authorship": note, "cases": sorted({r["case"] for r in gr}), "business_comparable_cases": comparable,
                "runs": len(gr), "modes": _mode_block(gr), "per_case": _cases(gr), "paired": pairs,
                "missing_pairs": _missing(gr),
            }
            if groups[g]["missing_pairs"]:
                findings.append(Finding("warning", "missing_pairs", f"set {n}/{g}: some (case, repeat) lack a mode that their file contains"))
        result_sets.append({
            "id": n, "compatibility": {k: v for k, v in s["key"].items() if k != "freeze_components"},
            "freeze_components": s["key"]["freeze_components"],
            "sources": [{"label": x["label"], "sha256": x["sha256"], "bytes": x["bytes"], "rows": len(x["rows"]),
                         "repeats": sorted({r["repeat"] for r in x["rows"]}), "report_version": x["doc"].get("report_version"),
                         "freeze_recorded_at": (x["doc"]["experiment"].get("freeze") or {}).get("recorded_at")} for x in s["sources"]],
            "groups": groups,
        })
    return {
        "tool": "releasepilot eval-compare", "provenance_note": "source hashes are SHA-256 of the files as supplied; this is not a digital signature",
        "inputs": len(list(paths)), "valid_sources": len(sources), "sets": result_sets,
        "findings": findings, "errors": sum(f["severity"] == "error" for f in findings),
        "not_claimed": "No result here is evidence of accuracy on unseen applications; developer-authored cases were visible during development.",
    }


def _frac(p):
    return f"{p[0]}/{p[1]}"


def markdown(res):
    out = ["# ReleasePilot report comparison", "", f"_{res['provenance_note']}._", ""]
    out.append(f"Inputs: {res['inputs']}; valid: {res['valid_sources']}; integrity errors: **{res['errors']}**.")
    if res["findings"]:
        out += ["", "## Findings", "", "| Severity | Code | Source | Detail |", "|---|---|---|---|"]
        out += [f"| {f['severity']} | {f['code']} | {f.get('source') or ''} | {f['detail']} |" for f in res["findings"]]
    for s in res["sets"]:
        c = s["compatibility"]
        out += ["", f"## Evidence set {s['id']}", "", f"suite `{c['suite']}`, origin {c['origin']}, state `{c['state']}`, help notes {c['help_notes']}, "
                f"planner origin `{c['planner_origin']}`, contract {c['action_contract']}, providers {c['model_providers'] or 'none'}, release {[r[:12] for r in c['release']]}", ""]
        out += ["| Source | Rows | Repeats | SHA-256 |", "|---|---:|---|---|"]
        out += [f"| {x['label']} | {x['rows']} | {x['repeats']} | `{x['sha256'][:16]}…` |" for x in s["sources"]]
        for g, b in s["groups"].items():
            out += ["", f"### Group `{g}` ({b['runs']} runs)", "", f"_{b['authorship']}_", ""]
            out += ["| Mode | Matched | Business | Coverage | Abstained | Wrong action | Wrong customer | False incidents | Attempts | Tokens (reported) | Token coverage | Elapsed s | Pooled median s |",
                    "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
            for mode, m in b["modes"].items():
                tk = m["tokens"]
                out.append(f"| {mode} | {_frac(m['matched'])} | {_frac(m['business_accuracy'])} | {_frac(m['coverage'])} | {_frac(m['abstained'])} | "
                           f"{_frac(m['wrong_action'])} | {_frac(m['wrong_customer'])} | {_frac(m['false_application_incidents'])} | {m['provider_attempts']} | "
                           f"{tk['reported_total']} | {_frac(tk['runs_with_complete_usage'])} | {m['elapsed_s']} | {m['elapsed_s_median_pooled']} |")
            out += ["", "Provider requests are **unknown**: attempts are not HTTP request counts." if any(m["provider_request_count"] == "unknown" for m in b["modes"].values()) else "",
                    "", "| Case | " + " | ".join(MODES) + " |", "|---|" + "---|" * len(MODES)]
            for case, per in b["per_case"].items():
                out.append(f"| {case} | " + " | ".join((f"{per[m]['correct']}/{per[m]['n']} ({per[m]['attempts']} att.)" if m in per else "–") for m in MODES) + " |")
            out += ["", "Paired outcomes (same source file, case and repeat):", ""]
            out += [f"- {k}: {json.dumps(v)}" for k, v in b["paired"].items()]
            if b["missing_pairs"]:
                out.append(f"- missing pairs: {len(b['missing_pairs'])}")
    out += ["", f"> {res['not_claimed']}", ""]
    return "\n".join(out)
