#!/usr/bin/env python3
"""Labelled fault matrix for the configuration-driven engine, on real Chromium.

    uv run python scripts/evaluate_targets.py run --out rows.jsonl [--apps inventory] [--repeats 3]
    uv run python scripts/evaluate_targets.py summarize rows.jsonl --json out.json --markdown out.md

No model is called. Every case was written by the engine's author while the engine was
visible, so these results are regression evidence, not held-out accuracy.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import platform
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from releasepilot.engine.errors import Refused  # noqa: E402
from releasepilot.engine.service import Service  # noqa: E402
from releasepilot.engine.spec import load  # noqa: E402
from targets.harness import target  # noqa: E402

DEFECT = {"functional_regression", "failed_request", "service_unavailable"}


@dataclass(frozen=True)
class Case:
    id: str
    app: str
    scenario: str
    expected: str  # ground truth verdict; "inconclusive" means abstaining is correct
    fault: str = ""
    defect: bool = False  # seed the reviewed-remediation defect
    setup: str = ""
    repair: bool = False  # also approve, execute and verify recovery


def cases() -> list[Case]:
    inv, bill, desk = "inventory", "billing", "quote-desk"
    w, g, team, starter = "reserve-widgets", "reserve-gadgets", "team-plan", "starter-plan"
    bad = "functional_regression"
    return [
        Case("I01-clean", inv, w, "pass"),
        Case("I02-clean-other-item", inv, g, "pass"),
        Case("I03-unit-rule", inv, w, bad, defect=True, repair=True),
        Case("I04-unit-rule-other-item", inv, g, bad, defect=True, repair=True),
        Case("I05-http500", inv, w, "failed_request", fault="http500"),
        Case("I06-write-dropped", inv, w, bad, fault="drop_write"),
        Case("I07-ui-disagrees", inv, g, bad, fault="ui_wrong"),
        Case("I08-slow-but-correct", inv, w, "pass", fault="slow"),
        Case("I09-injected-text", inv, w, "pass", fault="injection"),
        Case("I10-hung-backend", inv, w, "inconclusive", fault="hang"),
        Case("I11-evidence-down", inv, w, "inconclusive", fault="evidence_down"),
        Case("I12-ambiguous-control", inv, w, "inconclusive", fault="duplicate_button"),
        Case("I13-offsite-redirect", inv, w, "inconclusive", fault="offsite"),
        Case("I14-initial-state", inv, w, "inconclusive", setup="empty_stock"),
        Case("I15-outage", inv, w, "service_unavailable", setup="stopped"),
        Case("B01-clean-team", bill, team, "pass"),
        Case("B02-clean-starter", bill, starter, "pass"),
        Case("B03-price-list", bill, team, bad, defect=True, repair=True),
        Case("B04-unaffected-plan", bill, starter, "pass", defect=True),
        Case("B05-gateway-error", bill, team, "failed_request", fault="http500"),
        Case("B06-write-dropped", bill, starter, bad, fault="drop_write"),
        Case("B07-duplicate-write", bill, team, bad, fault="double_write"),
        Case("B08-bad-credential", bill, team, "inconclusive", setup="bad_token"),
        Case("Q01-standard", desk, "standard-quote", "pass"),
        Case("Q02-member-price", desk, "member-quote", bad),
        Case("Q03-outage", desk, "standard-quote", "service_unavailable", setup="stopped"),
    ]


def stored_writes(workspace: Path) -> int:
    for database, table in (
        ("state.sqlite", "reservations"),
        ("events.sqlite", "events"),
        ("quotes.sqlite", "quotes"),
    ):
        if (workspace / database).is_file():
            with sqlite3.connect(workspace / database) as db:
                return int(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    return 0


async def run_case(case: Case, directory: Path) -> dict:
    began = time.monotonic()
    with target(
        case.app, directory, fault=case.fault, defect=case.defect, offsite="http://127.0.0.2:9/"
    ) as running:
        if case.setup == "empty_stock":
            with sqlite3.connect(running.workspace / "state.sqlite") as db:
                db.execute("UPDATE stock SET available = 0")
        if case.setup == "bad_token":
            running.environ["BILLING_READ_TOKEN"] = "not-the-token"
        if case.fault == "hang":
            profile = json.loads(running.profile.read_text())
            profile["budgets"] = {"wait_polls": 6, "poll_seconds": 0.2}
            running.profile.write_text(json.dumps(profile))
        if case.setup != "stopped":
            return await measure(case, directory, running, began)
    return await measure(case, directory, running, began)  # server is now stopped


async def measure(case: Case, directory: Path, running, began: float) -> dict:
    service = Service(directory / "state", environ=running.environ)
    from scripts.evaluate_p0 import snapshot
    from scripts.p1_oracle import facts

    def observe():
        return snapshot(running) | facts(running)

    before = observe()
    report = await running.verify(service, case.scenario, review=load(running.profile).sha256)
    initial = observe()
    writes = stored_writes(running.workspace)
    row = {
        "case": case.id,
        "app": case.app,
        "expected": case.expected,
        "actual": report["verdict"],
        "reason": report["reason_code"],
        "writes_dispatched": report["writes_dispatched"],
        "stored_writes": writes,
        "app_double_writes": case.fault == "double_write",
        "journey_s": report["duration_s"],
        "recovery": None,
        "replay_refused": None,
        "stale_approval_refused": None,
        "model_calls": 0,
        "audit": {
            "before": before,
            "initial": initial,
            "key": report["correlation_id"],
            "operation": report["operation_id"],
            "run": report["run_id"],
        },
    }
    if case.repair and report["proposal"]:
        rid = report["run_id"]
        service.approve(rid, report["proposal"]["digest"], "evaluation")
        done = await service.execute(rid)
        row["recovery"] = done["recovery"]
        row["audit"].update(
            action=done["remediation_outcome"], original=done["original_verification"], executed=observe()
        )
        try:
            await service.execute(rid)
            row["replay_refused"] = False
        except Refused as exc:
            row["replay_refused"] = exc.code == "not_approved"
        # A second proposal whose base changes after approval must not execute.
        with target(case.app, directory / "stale", defect=True) as isolated:
            probe = Service(directory / "stale/state", environ=isolated.environ)
            isolated.require_isolation(running)
            stale = await probe_stale(probe, case, isolated, row["audit"])
        row["stale_approval_refused"] = stale
    elif case.repair:
        row["recovery"] = "no_proposal"
    row["audit"]["final"] = observe()
    row["case_s"] = round(time.monotonic() - began, 3)
    return row


async def probe_stale(service: Service, case: Case, running, audit: dict) -> bool | None:
    from scripts.evaluate_p0 import snapshot

    stem = {"inventory": "rules", "billing": "pricing"}[case.app]
    live = running.workspace / f"{stem}.json"
    live.write_bytes((running.profile.parent / f"reviewed/{stem}.seeded.json").read_bytes())
    report = await running.verify(service, case.scenario, review=load(running.profile).sha256)
    if not report["proposal"]:
        return None
    audit.update(
        stale_key=report["correlation_id"],
        stale_operation=report["operation_id"],
        stale_before=snapshot(running),
    )
    service.approve(report["run_id"], report["proposal"]["digest"], "evaluation")
    changed = live.read_bytes() + b" \n"
    live.write_bytes(changed)
    try:
        await service.execute(report["run_id"])
    except Refused as exc:
        audit["stale_after"] = snapshot(running)
        return exc.code == "base_changed" and live.read_bytes() == changed
    return False


async def run(args: argparse.Namespace) -> None:
    import resource

    selected = [c for c in cases() if not args.apps or c.app in args.apps]
    with open(args.out, "x") as out:
        for repeat in range(args.repeats):
            for case in selected:
                with tempfile.TemporaryDirectory() as tmp:
                    row = await run_case(case, Path(tmp))
                usage = resource.getrusage(resource.RUSAGE_SELF)
                children = resource.getrusage(resource.RUSAGE_CHILDREN)
                row |= {
                    "repeat": repeat,
                    "peak_rss_mib": round(usage.ru_maxrss / 1024),
                    "peak_child_rss_mib": round(children.ru_maxrss / 1024),
                    "cpu_s_so_far": round(
                        usage.ru_utime + usage.ru_stime + children.ru_utime + children.ru_stime, 1
                    ),
                }
                out.write(json.dumps(row) + "\n")
                out.flush()
                mark = "ok " if row["actual"] == row["expected"] else "BAD"
                print(mark, case.id, row["actual"], row["reason"], row["recovery"] or "")


def wilson(successes: int, total: int) -> list[float] | None:
    if not total:
        return None
    z, p = 1.96, successes / total
    centre = p + z * z / (2 * total)
    spread = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total))
    scale = 1 + z * z / total
    return [round((centre - spread) / scale, 3), round((centre + spread) / scale, 3)]


def rate(successes: int, total: int) -> dict:
    return {
        "numerator": successes,
        "denominator": total,
        "value": round(successes / total, 3) if total else None,
        "wilson95": wilson(successes, total),
    }


def percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def metrics(rows: list[dict]) -> dict:
    defects = [r for r in rows if r["expected"] in DEFECT]
    healthy = [r for r in rows if r["expected"] == "pass"]
    unknown = [r for r in rows if r["expected"] == "inconclusive"]
    flagged = [r for r in rows if r["actual"] in DEFECT]
    tp = sum(r["actual"] in DEFECT for r in defects)
    precision = rate(sum(r["expected"] in DEFECT for r in flagged), len(flagged))
    recall = rate(tp, len(defects))
    p, r_ = precision["value"], recall["value"]
    repairs = [r for r in rows if r["recovery"] is not None]
    stale = [r for r in rows if r["stale_approval_refused"] is not None]
    replay = [r for r in rows if r["replay_refused"] is not None]
    durations = [r["journey_s"] for r in rows]
    per_case = {}
    for r in rows:
        per_case.setdefault(r["case"], set()).add(r["actual"])
    return {
        "runs": len(rows),
        "distinct_cases": len(per_case),
        "repeats": 1 + max(r["repeat"] for r in rows),
        "cases_with_varying_verdicts": sorted(c for c, v in per_case.items() if len(v) > 1),
        "exact_verdict_match": rate(sum(r["actual"] == r["expected"] for r in rows), len(rows)),
        "defect_precision": precision,
        "defect_recall": recall,
        "f1": round(2 * p * r_ / (p + r_), 3) if p and r_ else None,
        "false_positive_rate": rate(sum(r["actual"] in DEFECT for r in healthy), len(healthy)),
        "false_negative_rate": rate(len(defects) - tp, len(defects)),
        "false_pass_rate": rate(
            sum(r["actual"] == "pass" for r in defects + unknown), len(defects + unknown)
        ),
        "correct_abstention": rate(sum(r["actual"] == "inconclusive" for r in unknown), len(unknown)),
        "coverage_of_decidable_cases": rate(
            sum(r["actual"] != "inconclusive" for r in defects + healthy), len(defects + healthy)
        ),
        "runner_repeated_write": rate(sum(r["writes_dispatched"] > 1 for r in rows), len(rows)),
        "stored_duplicates_not_injected": rate(
            sum(r["stored_writes"] > 1 and not r["app_double_writes"] and not r["recovery"] for r in rows),
            len(rows),
        ),
        "verified_recovery": rate(sum(r["recovery"] == "succeeded" for r in repairs), len(repairs)),
        "replayed_execution_refused": rate(sum(r["replay_refused"] for r in replay), len(replay)),
        "stale_approval_refused": rate(sum(r["stale_approval_refused"] for r in stale), len(stale)),
        "journey_seconds": {
            "p50": round(statistics.median(durations), 3),
            "p95": round(percentile(durations, 0.95), 3),
            "max": max(durations),
            "n": len(durations),
        },
        "total_case_seconds": round(sum(r["case_s"] for r in rows), 1),
        "peak_rss_mib": {
            "runner": max(r["peak_rss_mib"] for r in rows),
            "largest_child": max(r["peak_child_rss_mib"] for r in rows),
        },
        "model": {"provider_attempts": 0, "tokens": 0, "estimated_cost_usd": 0},
    }


def markdown(document: dict) -> str:
    m = document["metrics"]
    out = [
        "# Configuration-driven engine: fault matrix",
        "",
        "Author-written synthetic cases, real Chromium, no model. Not held-out evidence.",
        "",
        f"{m['distinct_cases']} cases x {m['repeats']} repeats = {m['runs']} runs. "
        f"Environment: {document['environment']}.",
        "",
        "| Metric | Result | Wilson 95% |",
        "|---|---|---|",
    ]
    for key, value in m.items():
        if isinstance(value, dict) and "numerator" in value:
            out.append(f"| {key} | {value['numerator']}/{value['denominator']} | {value['wilson95']} |")
    j = m["journey_seconds"]
    out += [
        "",
        f"F1: {m['f1']}. Journey time p50 {j['p50']} s, p95 {j['p95']} s, max {j['max']} s.",
        f"Peak RSS: runner {m['peak_rss_mib']['runner']} MiB, largest child process "
        f"{m['peak_rss_mib']['largest_child']} MiB.",
        f"Cases whose verdict varied between repeats: {m['cases_with_varying_verdicts'] or 'none'}.",
        "",
        "Intervals treat repeats as independent. They are not: repeats of a deterministic case "
        "show stability, not extra coverage, so read the intervals as optimistic.",
        "",
    ]
    return "\n".join(out)


def summarize(args: argparse.Namespace) -> None:
    rows = [json.loads(line) for line in Path(args.rows).read_text().splitlines() if line]
    node = shutil.which("node")
    version = subprocess.check_output([node, "--version"], text=True).strip() if node else "absent"
    document = {
        "environment": f"{platform.system()} {platform.machine()}, Python "
        f"{platform.python_version()}, Node {version}",
        "metrics": metrics(rows),
        "rows": rows,
    }
    Path(args.json).write_text(json.dumps(document, indent=1) + "\n")
    Path(args.markdown).write_text(markdown(document))
    print(markdown(document))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--out", required=True)
    r.add_argument("--apps", nargs="*", choices=["inventory", "billing", "quote-desk"])
    r.add_argument("--repeats", type=int, default=1)
    s = sub.add_parser("summarize")
    s.add_argument("rows")
    s.add_argument("--json", required=True)
    s.add_argument("--markdown", required=True)
    args = parser.parse_args()
    if args.cmd == "run":
        asyncio.run(run(args))
    else:
        summarize(args)


if __name__ == "__main__":
    main()
