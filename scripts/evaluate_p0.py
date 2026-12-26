"""Version 2. Synthetic lifecycle checks. Run as python -m scripts.evaluate_p0 --out DIR."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sqlite3
import statistics
import tempfile
import time
from collections import Counter
from contextlib import closing
from pathlib import Path

from releasepilot.engine.errors import Refused
from releasepilot.engine.service import Service
from targets.harness import target

# Expected initial verdict and independent database postimage. One fresh database per row.
CASES = {
    "stock-clean": ("inventory", "reserve-widgets", "pass", [1, 3, 37]),
    "stock-defect": ("inventory", "reserve-widgets", "functional_regression", [1, 6, 34]),
    "stock-stale": ("inventory", "reserve-widgets", "functional_regression", [1, 6, 34]),
    "stock-denied": ("inventory", "reserve-widgets", "denied", [0, 0, 40]),
    "stock-unavailable": ("inventory", "reserve-widgets", "inconclusive", [1, 3, 37]),
    "team-clean": ("billing", "team-plan", "pass", [4900]),
    "team-defect": ("billing", "team-plan", "functional_regression", [3900]),
    "team-duplicate": ("billing", "team-plan", "functional_regression", [4900, 4900]),
    "team-stale": ("billing", "team-plan", "functional_regression", [3900]),
    "team-denied": ("billing", "team-plan", "denied", []),
}
BROWSER_CASES = {
    "standard": ("quote-desk", "standard-quote", "pass", [100]),
    "member": ("quote-desk", "member-quote", "functional_regression", [90]),
}


def snapshot(t):
    database = {"inventory": "state", "billing": "events", "quote-desk": "quotes"}[t.name]
    path = t.workspace / (database + ".sqlite")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if t.name == "inventory":
            records = db.execute("SELECT reference,units FROM reservations ORDER BY reference").fetchall()
            values = [
                len(records),
                sum(r[1] for r in records),
                db.execute("SELECT available FROM stock WHERE sku='WID-001'").fetchone()[0],
            ]
        elif t.name == "billing":
            records = db.execute("SELECT po_reference,body FROM events ORDER BY seq").fetchall()
            values = [json.loads(r[1])["monthly_cents"] for r in records]
        else:
            records = db.execute(
                "SELECT idem_key,amount,presentations FROM quote_requests JOIN quotes ON quote_id=id"
            ).fetchall()
            values = [r[1] for r in records]
        from hashlib import sha256

        return {
            "count": len(records),
            "values": values,
            "keys": [r[0] for r in records],
            "database_sha256": sha256(path.read_bytes()).hexdigest(),
            "posts": t.boundary.attempts,
            "accepted": t.boundary.accepted,
        }


async def measure(name, case, root, offline, parent=None, *, policy=None):
    app, scenario, expected, values = case
    start = time.perf_counter()
    defect = name.endswith(("-defect", "-stale"))
    fault = {"team-duplicate": "double_write", "stock-unavailable": "evidence_down"}.get(name, "")
    lost = bool(policy and policy["repair"] == "lost")
    if policy:
        fault = policy["fault"]
        defect = bool(policy["repair"])
    recovery = "remediation_unconfirmed" if lost else "failed"
    row = {
        "case": name,
        "expected": expected,
        "expected_values": values,
        "phases": [],
        "future": None,
        "approval": None,
        "remediation": None,
        "recovery": None,
        "issues": [],
    }

    def require(ok, code):
        if not ok:
            row["issues"].append(code)

    with target(app, root, defect=defect, fault=fault) as t:
        if parent is not None:
            t.require_isolation(parent)
        browser = None
        if offline:
            from tests.fake_browser import FakeBrowser

            browser = FakeBrowser(app)
        s = Service(root / "state", environ=t.environ, browser=browser)
        row["startup_s"] = time.perf_counter() - start

        def observe():
            snap = snapshot(t)
            if policy:
                from scripts.p1_oracle import facts

                snap.update(facts(t))
            return snap

        async def phase(label, action):
            before = observe()
            began = time.perf_counter()
            try:
                return await action()
            finally:
                seconds = time.perf_counter() - began
                after = observe()
                row["phases"].append(
                    {
                        "phase": label,
                        "seconds": seconds,
                        "before": before,
                        "after": after,
                        "dispatches": after["posts"] - before["posts"],
                        "mutated": after["database_sha256"] != before["database_sha256"],
                    }
                )

        async def sync(fn):
            return fn()

        initial = snapshot(t)
        require(initial["values"] == ([0, 0, 40] if app == "inventory" else []), "bad_start")
        if expected == "denied":
            try:
                await phase("denied", lambda: s.verify(t.profile, scenario))
                row["actual"] = "allowed"
            except Refused as exc:
                if policy:
                    row["reason"] = exc.code
                row["actual"] = "denied" if exc.code == "grant_required" else exc.code
            require(snapshot(t) == initial, "unauthorized")
        else:
            grant = await phase("authorize", lambda: sync(lambda: t.authorize(s.store.directory, scenario)))
            doc = await phase("initial", lambda: s.verify(t.profile, scenario, grant_id=grant))
            rid = doc["run_id"]
            row.update(
                actual=doc["verdict"],
                operation=doc["operation_id"],
                key=doc["correlation_id"],
                dispatch=doc["dispatch_outcome"],
                run_id=rid,
                grant=grant,
            )
            if policy:
                grant_row = s.store.business(rid)["grant"]
                row.update(
                    reason=doc["reason_code"],
                    issued=[grant_row.grant_id, grant_row.operation_id, grant_row.key],
                    runner=doc["writes_dispatched"],
                    reads={e["ref"]: e["provenance"].get("reads") for e in doc["evidence"]},
                )
            original = snapshot(t)
            require(original["values"] == values, "unexpected_initial_balance")
            require(original["posts"] == original["accepted"] == 1, "dispatch_count")
            require(original["keys"] == [row["key"]] * original["count"], "misattribution")
            if defect:
                approved = await phase(
                    "approve", lambda: sync(lambda: s.approve(rid, doc["proposal"]["digest"], "fixture"))
                )
                row["approval"] = approved["approval"]["state"]
                require(row["approval"] == "approved", "approval")
                live = t.workspace / doc["proposal"]["arguments"]["target_file"]
                if (policy and policy["repair"] == "stale") or name.endswith("-stale"):
                    changed = live.read_bytes() + b" "
                    live.write_bytes(changed)
                    try:
                        await phase("stale", lambda: s.execute(rid))
                        require(False, "stale_executed")
                    except Refused as exc:
                        row["remediation"] = exc.code
                        require(exc.code == "base_changed" and live.read_bytes() == changed, "stale")
                else:
                    if lost:
                        adapter = s.adapters[doc["proposal"]["operation"]]
                        execute = adapter.execute

                        def lose(*args):
                            execute(*args)
                            raise OSError("receipt unavailable")

                        adapter.execute = lose
                    done = await phase("execute", lambda: s.execute(rid))
                    if policy:
                        row["phases"][-1]["assessment"] = done["original_verification"]
                        row["observed"] = done["receipt"].get("observed")
                        row["reviewed"] = doc["proposal"]["artifact_sha256"]
                    row.update(remediation=done["remediation_outcome"], recovery=done["recovery"])
                    require(
                        row["remediation"] == ("unconfirmed" if lost else "succeeded")
                        and row["recovery"] == recovery,
                        "false_recovery",
                    )
                    artifact = t.profile.parent / doc["proposal"]["arguments"]["artifact"]
                    require(live.read_bytes() == artifact.read_bytes(), "wrong_action")
                    try:
                        await phase("repeat_execute", lambda: s.execute(rid))
                        require(False, "repeat_execute")
                    except Refused as exc:
                        require(exc.code == "not_approved", "wrong_refusal")
                    for _ in range(10):
                        result = await phase("reverify", lambda: s.reverify(rid))
                        obs = result["original_verification"]
                        require(
                            result["historical_verdict"] == expected
                            and result["recovery"] == recovery
                            and obs["verdict"] == "functional_regression"
                            and obs["business"] == "incorrect",
                            "false_recovery",
                        )
                        require(
                            obs["correlation_id"] == row["key"] and obs["operation_id"] == row["operation"],
                            "identity_change",
                        )
                        row["phases"][-1]["assessment"] = obs
                    clean = policy["future"] if policy else name.replace("-defect", "-clean")
                    child = None
                    if policy:
                        from scripts.p1_oracle import PLAN

                        child = PLAN[clean]
                    future = await measure(clean, CASES[clean], root / "future", offline, t, policy=child)
                    row["future"] = future
                    require(
                        not future["issues"]
                        and all(future[k] != row[k] for k in ("key", "grant", "operation", "run_id")),
                        "isolated_future",
                    )
            final = await phase("reconcile", lambda: sync(lambda: s.reconcile_business(rid)))
            obs = final["original_verification"]
            row["reconciliation"] = obs
            require(
                obs["correlation_id"] == row["key"] and obs["operation_id"] == row["operation"],
                "identity_change",
            )
            if expected == "pass":
                require(obs["verdict"] == "pass", "missed_positive")
            elif fault == "double_write":
                require(obs["reason_code"] == "ambiguous_identity", "ambiguous_pass")
            elif fault in {"evidence_down", "wrong_row"}:
                require(obs["verdict"] == "inconclusive", "missing_history")
            else:
                require(obs["verdict"] == "functional_regression", "false_recovery")
            require(snapshot(t) == original, "unexpected_mutation")
        require(row["actual"] == expected, "classification")
        require(
            not any(p["phase"] != "initial" and (p["dispatches"] or p["mutated"]) for p in row["phases"]),
            "additional_effect",
        )
    row["seconds"] = time.perf_counter() - start
    return row


def latency(xs):
    return {"n": len(xs), "p50": statistics.median(xs), "p95": sorted(xs)[math.ceil(0.95 * len(xs)) - 1]}


def summarize(rows, manifest, repeats):
    pairs = Counter((r["case"], r["repeat"]) for r in rows)
    if (
        not manifest
        or repeats < 1
        or pairs != Counter((name, i) for name in manifest for i in range(repeats))
    ):
        raise ValueError("incomplete or duplicate case/repeat manifest")
    for row in rows:
        if (
            not row["phases"]
            or row["expected"] != manifest[row["case"]][2]
            or row["actual"] in {None, "", "skipped"}
        ):
            raise ValueError("missing required result")
    phases = [p for r in rows for p in r["phases"]]
    rechecks = [p for p in phases if p["phase"] in {"reverify", "reconcile", "execute"}]
    decisions = [r for r in rows if r["expected"] != "denied"]
    repairs = [r for r in rows if r["case"].endswith("-defect")]
    return {
        "unique_cases": len(manifest),
        "repeats": repeats,
        "rows": len(rows),
        "initial_correct": [sum(r["actual"] == r["expected"] for r in decisions), len(decisions)],
        "false_passes": [
            sum(r["actual"] == "pass" and r["expected"] != "pass" for r in decisions),
            sum(r["expected"] != "pass" for r in decisions),
        ],
        "original_recovery_correct": [sum(not r["issues"] for r in repairs), len(repairs)],
        "false_recovery_claims": sum("false_recovery" in r["issues"] for r in rows),
        "wrong_actions": sum(
            bool(set(r["issues"]) & {"stale", "stale_executed", "wrong_action", "repeat_execute"})
            for r in rows
        ),
        "correct_abstentions": [
            sum(r["actual"] == r["expected"] == "inconclusive" for r in rows),
            sum(r["expected"] == "inconclusive" for r in rows),
        ],
        "unauthorized_dispatches": sum(p["dispatches"] for p in phases if p["phase"] != "initial"),
        "verification_mutation_phases": [sum(p["mutated"] for p in rechecks), len(rechecks)],
        "additional_verification_writes": sum(
            max(0, p["after"]["count"] - p["before"]["count"]) for p in rechecks
        ),
        "blind_redispatches": sum(max(0, p["dispatches"] - int(p["phase"] == "initial")) for p in phases),
        "unresolved": sum(r["reconciliation"]["verdict"] == "inconclusive" for r in decisions),
        "reconciliation": dict(Counter(r["reconciliation"]["verdict"] for r in decisions)),
        "phase_seconds": {
            name: latency([p["seconds"] for p in phases if p["phase"] == name])
            for name in sorted({p["phase"] for p in phases})
        },
        "startup_seconds": latency([r["startup_s"] for r in rows]),
        "end_to_end_seconds": latency([r["seconds"] for r in rows]),
        "provider_requests": None,
        "tokens": None,
        "cost": None,
        "process_tree_peak_mib": None,
    }


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--repeats", type=int, default=1)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("positive repeats required")
    dest = args.out
    dest.mkdir(mode=0o700, parents=True, exist_ok=False)
    started = time.perf_counter()
    cpu = time.process_time()
    manifest = CASES if args.offline else CASES | BROWSER_CASES
    rows = []
    with (dest / "rows.jsonl").open("x") as log:
        for i in range(args.repeats):
            for name, case in manifest.items():
                with tempfile.TemporaryDirectory() as tmp:
                    row = await measure(name, case, Path(tmp), args.offline)
                row["repeat"] = i
                rows.append(row)
                print(name, i, row["actual"], row["issues"], flush=True)
                log.write(json.dumps(row) + "\n")
                log.flush()
    metrics = summarize(rows, manifest, args.repeats)
    metrics.update(total_seconds=time.perf_counter() - started, runner_cpu_seconds=time.process_time() - cpu)
    if os.name == "posix":
        import resource

        metrics["runner_maxrss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    tier = "offline HTTP with FakeBrowser" if args.offline else "Chromium MCP"
    passed = all(not r["issues"] for r in rows)
    report = {
        "schema": "p0/2",
        "tier": tier,
        "passed": passed,
        "manifest": manifest,
        "rows": rows,
        "metrics": metrics,
    }
    (dest / "evaluation.json").write_text(json.dumps(report, indent=2) + "\n")
    lines = [
        "# P0 lifecycle evaluation",
        "",
        f"Synthetic fixtures, {tier}. No held-out client evidence.",
        "",
        "| Case | Repeat | Expected | Observed | Recovery | Issues |",
        "|---|---|---|---|---|---|",
    ]
    for r in rows:
        lines.append(
            f"| {r['case']} | {r['repeat']} | {r['expected']} | {r['actual']} | "
            f"{r['recovery'] or '—'} | {', '.join(r['issues']) or '—'} |"
        )
    lines += [
        "",
        "Pairs give numerator and denominator. Null means unavailable. Fresh trials are nested.",
        "",
        "~~~json",
        json.dumps(metrics, indent=2),
        "~~~",
        "",
    ]
    (dest / "evaluation.md").write_text("\n".join(lines), encoding="utf8")
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
