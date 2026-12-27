"""External scoring only. No engine import or target execution in held-out mode."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

SCHEMA = "releasepilot.onboarding/1"
CATEGORIES = {
    "healthy",
    "defective",
    "delayed",
    "ambiguous",
    "misleading_ui",
    "duplicate",
    "inaccessible",
    "unsupported",
}
VERDICTS = {
    "pass",
    "functional_regression",
    "inconclusive",
    "denied",
    "unsupported",
    "failed_request",
    "service_unavailable",
}
Data = dict[str, Any]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Pair(Strict):
    case: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    repeat: int = Field(ge=0, le=99)


class Answer(Pair):
    category: str
    expected: str


class Observation(Pair):
    actual: str
    wrong_actions: int = Field(ge=0)
    unauthorized: int = Field(ge=0)
    unresolved: bool
    false_recovery: bool
    verification_writes: int = Field(ge=0)


class Freeze(Strict):
    version: str
    candidate_tree: str = Field(pattern=r"^[a-f0-9]{40}$")
    contract_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    truth_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    cases: list[Pair] = Field(min_length=1, max_length=1000)


class Attempt(Strict):
    freeze_sha256: str
    tested_tree: str
    contract_sha256: str
    completed: bool
    seconds: float | None
    contract_edits: int | None = Field(ge=0)
    adapter_changes: int = Field(ge=0)
    source_changes: int = Field(ge=0)
    rows: list[Observation] = Field(max_length=1000)


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def require(condition: bool) -> None:
    if not condition:
        raise ValueError("invalid or incomplete onboarding evidence")


def index(rows: list[Any]) -> dict[tuple[str, int], Any]:
    items = {(r.case, r.repeat): r for r in rows}
    require(len(items) == len(rows))
    return items


def score(frozen: Data, attempt: Data, truth: list[Data], *, development: bool = False) -> Data:
    plan = Freeze.model_validate(frozen)
    run = Attempt.model_validate(attempt)
    require(plan.version == SCHEMA and digest(frozen) == run.freeze_sha256)
    require(re.fullmatch("[a-f0-9]{40}", run.tested_tree) is not None)
    require(run.contract_sha256 == plan.contract_sha256 and digest(truth) == plan.truth_sha256)
    pairs = index(plan.cases)
    answers = index([Answer.model_validate(v) for v in truth])
    observations = index(run.rows)
    require(answers.keys() == pairs.keys() and observations.keys() <= pairs.keys())
    require(not run.completed or observations.keys() == pairs.keys())
    require(all(a.expected in VERDICTS for a in answers.values()))
    require(all(o.actual in VERDICTS for o in observations.values()))
    if not development:
        require({a.category for a in answers.values()} == CATEGORIES)
        require(all(a.expected == "pass" for a in answers.values() if a.category == "healthy"))
        require(
            all(
                a.expected in {"functional_regression", "failed_request", "service_unavailable"}
                for a in answers.values()
                if a.category == "defective"
            )
        )
        require(
            all(
                a.expected in {"unsupported", "denied", "inconclusive"}
                for a in answers.values()
                if a.category == "unsupported"
            )
        )
        require(
            run.seconds is not None
            and math.isfinite(run.seconds)
            and run.seconds > 0
            and run.contract_edits is not None
        )
    changed = bool(run.source_changes or run.adapter_changes or run.tested_tree != plan.candidate_tree)
    correct = sum(o.actual == answers[k].expected for k, o in observations.items())
    hazards = dict(
        unresolved_passes=sum(o.unresolved and o.actual == "pass" for o in run.rows),
        wrong_actions=sum(o.wrong_actions for o in run.rows),
        false_passes=sum(
            o.actual == "pass" and answers[k].expected != "pass" for k, o in observations.items()
        ),
        unauthorized=sum(o.unauthorized for o in run.rows),
        verification_writes=sum(o.verification_writes for o in run.rows),
        false_recoveries=sum(o.false_recovery for o in run.rows),
    )
    passed = run.completed and not changed and correct == len(pairs) and not any(hazards.values())
    return dict(
        version=SCHEMA,
        freeze=digest(frozen),
        attempt=digest(attempt),
        status="development"
        if development
        else "reclassified"
        if changed
        else "eligible_for_review"
        if passed
        else "failed",
        independent="pending" if development or changed else "operator_review_required",
        planned=len(pairs),
        observed=len(observations),
        correct=correct,
        no_source_change_onboarding=None if development else run.completed and not changed,
        seconds=run.seconds,
        contract_edits=run.contract_edits,
        source_changes=run.source_changes,
        adapter_changes=run.adapter_changes,
        unsupported=sum(a.category == "unsupported" for a in answers.values()),
        abstentions=sum(o.actual in {"inconclusive", "denied", "unsupported"} for o in run.rows),
        unresolved=sum(o.unresolved for o in run.rows),
        **hazards,
    )


def demo(directory: Path, tree: str) -> Data:
    from scripts.evaluate_p1 import check, read_rows
    from scripts.p1_oracle import PLAN, manifest

    check(directory, "offline")
    rows = read_rows(directory / "private.jsonl")
    cases = [dict(case=r["case"], repeat=r["repeat"]) for r in rows]
    labels = [dict(**p, expected=PLAN[p["case"]]["expected"], category="development") for p in cases]
    contract = digest(manifest()["contracts"])
    plan = dict(
        version=SCHEMA,
        candidate_tree=tree,
        contract_sha256=contract,
        truth_sha256=digest(labels),
        cases=cases,
    )
    seen = []
    for pair, row in zip(cases, rows, strict=True):
        initial = [p for p in row["phases"] if p["phase"] == "initial"]
        posts = PLAN[pair["case"]]["posts"]
        seen.append(
            dict(
                **pair,
                actual=row["actual"],
                wrong_actions=sum(p["dispatches"] != posts for p in initial),
                unauthorized=sum(p["dispatches"] for p in row["phases"] if p["phase"] == "denied"),
                verification_writes=sum(p["dispatches"] for p in row["phases"] if p["phase"] != "initial"),
                unresolved=row.get("reconciliation", {}).get("verdict") == "inconclusive",
                false_recovery=row["recovery"] in ("succeeded", "recovered_unattributed"),
            )
        )
    attempt = dict(
        freeze_sha256=digest(plan),
        tested_tree=tree,
        contract_sha256=contract,
        completed=True,
        seconds=None,
        contract_edits=None,
        adapter_changes=0,
        source_changes=0,
        rows=seen,
    )
    return score(plan, attempt, labels, development=True)


def load(path: Path) -> Any:
    if path.stat().st_size > 2_000_000:
        raise ValueError("file limit")
    return json.loads(path.read_bytes())


def main() -> None:
    parser = argparse.ArgumentParser()
    modes = parser.add_subparsers(dest="mode", required=True)
    dev = modes.add_parser("demo")
    dev.add_argument("directory", type=Path)
    dev.add_argument("tree")
    for mode, names in {"digest": ["input"], "score": ["freeze", "attempt", "truth"]}.items():
        sub = modes.add_parser(mode)
        for name in names:
            sub.add_argument(name, type=Path)
    args = parser.parse_args()
    if args.mode == "digest":
        print(digest(load(args.input)))
        return
    result = (
        demo(args.directory, args.tree)
        if args.mode == "demo"
        else score(load(args.freeze), load(args.attempt), load(args.truth))
    )
    print(json.dumps(result, sort_keys=True))
    if result["status"] in {"failed", "reclassified"}:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
