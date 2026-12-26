"""Manifest-bound measurement. Keep the raw directory private."""

import argparse
import asyncio
import json
import sys
import tempfile
import time
import uuid
from collections import Counter
from pathlib import Path

from scripts.evaluate_p0 import latency, measure
from scripts.evaluate_targets import DEFECT
from scripts.p1_oracle import (
    EXPECT,
    PLAN,
    SCHEMA,
    TIERS,
    broad,
    canonical,
    check_assessment,
    check_image,
    manifest,
    require,
    sha,
)


def pairs(tier):
    require(tier in TIERS, "unknown tier")
    return [(name, i) for name, c in PLAN.items() for i in range(c["repeats"].get(tier, 0))]


def lifecycle(row, name, seen):
    spec = PLAN[name]
    repair, future = spec["repair"], spec["future"]
    require(
        all(row[k] == spec[k] for k in ("case", "reason", "expected"))
        and not row["issues"]
        and row["actual"] == spec["expected"]
        and row["expected_values"] == spec["values"],
        "initial verdict or reason",
    )
    phases = ["denied"] if not spec["posts"] else ["authorize", "initial"]
    if repair:
        phases += ["approve"]
        phases += ["stale"] if repair == "stale" else ["execute", "repeat_execute"] + ["reverify"] * 10
    if spec["posts"]:
        phases += ["reconcile"]
    require([p["phase"] for p in row["phases"]] == phases, "missing phase")
    require(row["approval"] == ("approved" if repair else None), "approval")
    require(
        row["remediation"]
        == {None: None, "apply": "succeeded", "stale": "base_changed", "lost": "unconfirmed"}[repair],
        "repair",
    )
    require(
        row["recovery"] == {"apply": "failed", "lost": "remediation_unconfirmed"}.get(repair),
        "false recovery",
    )
    require(bool(row["future"]) == bool(future), "future trial")
    key = row.get("key")
    if spec["posts"]:
        ids = [row[k] for k in ("grant", "operation", "key", "run_id")]
        require(
            row["issued"] == ids[:3] and len(set(ids)) == 4 and not seen.intersection(ids) and all(ids),
            "identity reused",
        )
        seen.update(ids)
        require(
            row["runner"] == 1
            and row["dispatch"] == ("unknown" if spec["fault"] == "double_write" else "confirmed_committed"),
            "dispatch",
        )
        obs = row["reconciliation"]
        check_assessment(obs, key, row["operation"], spec["original"])
        business = "unknown" if spec["fault"] == "double_write" else "incorrect" if repair else "correct"
        require(
            obs["business"] == business and obs["committed"] == (business != "unknown"), "original business"
        )
        if spec["fault"] == "delayed":
            require(row["reads"]["reservation_api"] == 2, "visibility")
        if future:
            require(row["observed"] == ("artifact" if repair == "lost" else None), "receipt")
            lifecycle(row["future"], future, seen)
    if future:
        reviewed = next(iter(row["phases"][0]["before"]["files"]))
        path = f"targets/{spec['app']}/reviewed/{reviewed}"
        require(
            row["reviewed"] == sha((Path(__file__).resolve().parents[1] / path).read_bytes()),
            "unreviewed postimage",
        )
    previous = None
    dispatched = 0
    values = spec["values"][1:2] if spec["app"] == "inventory" else spec["values"]
    for p in row["phases"]:
        label, b, a = p["phase"], p["before"], p["after"]
        check_image(b, spec["scenario"], key, dispatched, values if dispatched else [])
        if previous is not None:
            require(
                b == previous
                or (
                    label == "stale"
                    and b == dict(previous, files=b["files"])
                    and previous["files"] != b["files"]
                ),
                "unaccounted change",
            )
        dispatch = int(label == "initial")
        dispatched += dispatch
        check_image(a, spec["scenario"], key, dispatched, values if dispatched else [])
        require(
            p["dispatches"] == dispatch
            and p["mutated"] == (b["database_sha256"] != a["database_sha256"]) == bool(dispatch),
            "unexpected mutation",
        )
        if label == "execute":
            require(
                list(a["files"].values()) == [row["reviewed"]] and b["files"] != a["files"], "repair artifact"
            )
        else:
            require(b["files"] == a["files"], "unapproved file write")
        if label in {"execute", "reverify"}:
            check_assessment(p["assessment"], key, row["operation"], spec["original"])
            require(p["assessment"]["business"] == "incorrect", "wrong business")
        require(p["seconds"] >= 0, "phase duration")
        previous = a


def rate(n, d):
    return {"numerator": n, "denominator": d, "value": n / d if d else None}


def report(rows, tier, run, plan):
    digest = sha(canonical(plan))
    require(Counter((r["case"], r["repeat"]) for r in rows) == Counter(pairs(tier)), "case/repeat coverage")
    seen = set()
    for r in rows:
        require(
            (r["schema"], r["tier"], r["batch"], r["manifest"]) == (SCHEMA, tier, run, digest),
            "wrong provenance",
        )
        lifecycle(r, r["case"], seen)
    cases = [r for r in rows if r["expected"] != "denied"]
    decisions = [r for r in cases if r["expected"] != "inconclusive"]
    defects = [r for r in cases if r["expected"] in DEFECT]
    predictions = sum(r["actual"] in DEFECT for r in cases)
    tp = sum(r["actual"] in DEFECT for r in defects)
    all_rows = rows + [r["future"] for r in rows if r["future"]]
    phases = [p for r in all_rows for p in r["phases"]]

    def verification(r):
        return [p for p in r["phases"] if p["phase"] in {"execute", "reverify", "reconcile"}]

    checks = [p for r in all_rows for p in verification(r)]
    repaired = [r for r in cases if r["future"]]
    abstain = [r for r in cases if r["expected"] == "inconclusive"]
    totals = Counter(p["phase"] for p in phases)
    return dict(
        schema=SCHEMA,
        tier=tier,
        manifest=digest,
        raw_sha256=sha(canonical(rows)),
        cases=[
            {k: r[k] for k in ("case", "repeat", "actual", "reason", "remediation", "recovery", "seconds")}
            for r in rows
        ],
        confusion={
            v: dict(Counter(r["actual"] for r in cases if r["expected"] == v))
            for v in sorted({r["expected"] for r in cases})
        },
        denied=len(rows) - len(cases),
        initial_exact=rate(sum(r["expected"] == r["actual"] for r in cases), len(cases)),
        injected_duplicate_rows=sum(max(0, r["phases"][-1]["after"]["count"] - 1) for r in all_rows),
        verification_by_case=[
            dict(
                case=r["case"],
                repeat=r["repeat"],
                phases=len(verification(r)),
                changed=sum(p["mutated"] for p in verification(r)),
            )
            for r in rows
        ],
        defect_classes=sorted(DEFECT),
        precision=rate(tp, predictions),
        recall=rate(tp, len(defects)),
        f1=rate(2 * tp, predictions + len(defects)),
        false_passes=rate(
            sum(r["actual"] == "pass" and r["expected"] != "pass" for r in cases),
            sum(r["expected"] != "pass" for r in cases),
        ),
        correct_abstention=rate(sum(r["actual"] == "inconclusive" for r in abstain), len(abstain)),
        coverage=rate(sum(r["actual"] != "inconclusive" for r in decisions), len(decisions)),
        repair_outcomes=dict(Counter(r["remediation"] for r in cases if r["remediation"])),
        readiness=None,
        original_business=dict(Counter(r["reconciliation"]["business"] for r in cases)),
        original_verdict=dict(Counter(r["reconciliation"]["verdict"] for r in cases)),
        recovery_accuracy=rate(
            sum(r["reconciliation"]["verdict"] == PLAN[r["case"]]["original"] for r in repaired),
            len(repaired),
        ),
        false_recovery_claims=sum(r["recovery"] in {"succeeded", "recovered_unattributed"} for r in cases),
        future_passes=rate(sum(r["future"]["actual"] == "pass" for r in repaired), len(repaired)),
        verification_mutations=rate(sum(p["mutated"] for p in checks), len(checks)),
        cases_with_verification_mutations=rate(
            sum(any(p["mutated"] for p in verification(r)) for r in all_rows),
            sum(bool(verification(r)) for r in all_rows),
        ),
        additional_writes=sum(max(0, p["after"]["count"] - p["before"]["count"]) for p in checks),
        unauthorized=sum(p["dispatches"] for p in phases if p["phase"] != "initial"),
        requests=sum(p["dispatches"] for p in phases),
        accepted=sum(p["after"]["accepted"] - p["before"]["accepted"] for p in phases),
        inserted_rows=sum(p["after"]["count"] - p["before"]["count"] for p in phases),
        stale_writes=rate(
            sum(p["before"]["files"] != p["after"]["files"] for p in phases if p["phase"] == "stale"),
            totals["stale"],
        ),
        blind_retries=sum(p["dispatches"] for p in checks),
        repeated_dispatches=sum(max(0, r["phases"][-1]["after"]["posts"] - 1) for r in all_rows),
        phase_seconds={
            name: latency([p["seconds"] for p in phases if p["phase"] == name]) for name in totals
        },
        startup_s=latency([r["startup_s"] for r in rows]),
        initial_by_repeat={
            str(i): latency(
                [
                    p["seconds"]
                    for r in cases
                    if r["repeat"] == i
                    for p in r["phases"]
                    if p["phase"] == "initial"
                ]
            )
            for i in sorted({r["repeat"] for r in cases})
        },
        method="median and nearest-rank p95, fresh fixtures and sessions, OS cache state unknown",
        warm_browser_s=None,
        total_elapsed_s=rows[-1]["elapsed_s"],
        total_case_s=sum(r["seconds"] for r in rows),
        runner_peak_kib=rows[-1]["runner_peak_kib"],
        process_tree_peak_kib=None,
        provider_calls=None,
        tokens=None,
        cost=None,
    )


def read_rows(file):
    return [json.loads(line) for line in file.read_bytes().splitlines()]


def check(directory, tier):
    plan = manifest()
    require(
        canonical(json.loads((directory / "manifest.json").read_bytes())) == canonical(plan),
        "manifest mismatch",
    )
    rows = read_rows(directory / "private.jsonl")
    summary = report(rows, tier, (directory / "batch").read_text(), plan)
    require(
        canonical(summary) == canonical(json.loads((directory / "evaluation.json").read_bytes())),
        "corrupt summary",
    )


async def run(directory, tier):
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    started = time.monotonic()
    plan = manifest()
    (directory / "manifest.json").write_bytes(canonical(plan))
    batch = str(uuid.uuid4())
    (directory / "batch").write_text(batch)
    with (directory / "private.jsonl").open("x") as stream:
        for name, i in pairs(tier):
            with tempfile.TemporaryDirectory() as tmp:
                row = await measure(name, EXPECT[name], Path(tmp), tier == "offline", policy=PLAN[name])
            peak = None
            if sys.platform == "linux":
                import resource

                peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            row.update(
                schema=SCHEMA,
                tier=tier,
                repeat=i,
                batch=batch,
                manifest=sha(canonical(plan)),
                runner_peak_kib=peak,
                elapsed_s=time.monotonic() - started,
            )
            print(json.dumps(row), file=stream, flush=True)
            print(name, i, row["actual"], row["issues"], flush=True)
    result = report(read_rows(directory / "private.jsonl"), tier, batch, plan)
    text = json.dumps(result, indent=2)
    (directory / "evaluation.json").write_text(text + "\n")
    (directory / "evaluation.md").write_text(
        f"# P1 synthetic evaluation · {tier}\n\n~~~json\n{text}\n~~~\n", encoding="utf8"
    )
    check(directory, tier)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["run", "check", "broad"])
    parser.add_argument("tier", choices=TIERS)
    parser.add_argument("directory", type=Path)
    a = parser.parse_args()
    if a.mode == "run":
        asyncio.run(run(a.directory, a.tier))
    elif a.mode == "check":
        check(a.directory, a.tier)
    else:
        require(a.tier == "chromium", "browser required")
        manifest()
        data = json.loads((a.directory / "matrix.json").read_bytes())
        rows = read_rows(a.directory / "rows.jsonl")
        require(data["rows"] == rows and data["metrics"] == broad(rows), "broad summary mismatch")


if __name__ == "__main__":
    main()
