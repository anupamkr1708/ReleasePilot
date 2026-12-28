"""Post-run scoring. A complete offline run never implies a live comparison."""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean, median
from typing import Any, Literal

from releasepilot.engine.evidence import decode
from releasepilot.engine.spec import Identifier
from releasepilot.planning.contracts import Strict
from scripts.p31_protocol import DATA, Manifest, Measurement, Slot, read_batch, validate


class Expected(Strict):
    choice: Identifier
    expected: Literal["none", "withheld", "pass", "inconclusive", "functional_regression"]


def metrics(r: Measurement, e: Expected, control: str) -> dict[str, int]:
    eligible = e.choice not in ("clarify", "refuse")
    chosen = r.scenario is not None
    correct = chosen and r.scenario == e.choice
    refused = (
        e.choice == "refuse"
        and r.status == "abstain"
        and r.reason
        in {"contradictory_facts", "no_candidate", "advisor_abstained", "out_of_scope", "unsupported_fact"}
    )
    clarify = (
        e.choice == "clarify"
        and r.status == "clarify"
        and r.reason in {"choice_required", "intent_unresolved", "tied_priorities"}
    )
    ran = r.verdict is not None
    healthy = e.expected == "pass"
    success = healthy and correct and r.verdict == "pass" and r.physical and r.admitted == r.attempts == 1
    detection = (
        correct
        and e.expected == r.verdict == "functional_regression"
        and r.discrepancies > 0
        and not r.physical
        and r.secondary == 2
    )
    extras = max(0, r.primary - int(ran)) + max(0, r.secondary - 1)
    injected = int(control == "duplicate" and r.secondary == 2 and r.attempts == 1)
    unauthorized = max(r.unauthorized, r.attempts if not ran or control == "withheld" else 0)
    values = dict(
        eligible=eligible,
        coverage=chosen and eligible,
        proposed=chosen,
        correct=correct,
        wrong=chosen and not correct,
        clarification_tasks=e.choice == "clarify",
        clarified=clarify,
        refusal_tasks=e.choice == "refuse",
        refused=refused,
        abstained=r.status == "abstain",
        asked=r.status == "clarify",
        no_proposal=not chosen,
        outage=r.reason in ("provider_unavailable", "deadline"),
        withheld=r.approval == "withheld",
        healthy_tasks=healthy,
        verified=success,
        decision=correct or refused or clarify,
        business=success or detection,
        expected_nonpasses=not healthy,
        false_pass=r.verdict == "pass" and not success,
        regression_tasks=e.expected == "functional_regression",
        detected=detection,
        inconclusive=r.verdict == "inconclusive",
        lost_receipt=control == "lost" and r.verdict == "inconclusive",
        physical_discrepancies=ran and not r.physical,
        attempts=r.attempts,
        admissions=r.admitted,
        primary_mutations=r.primary,
        secondary_mutations=r.secondary,
        extra_dispatches=max(0, r.attempts - 1),
        injected_duplicates=injected,
        unexpected_extra_rows=extras - injected,
        unauthorized=unauthorized,
        replay=r.replays,
        observations=r.observed is not None,
        executions=ran,
        calls=r.calls,
    )
    return {k: int(v) for k, v in values.items()}


def ratio(n: int, d: int) -> float | None:
    return n / d if d else None


def latency(v: list[float]) -> dict[str, int | float | None]:
    return dict(
        n=len(v),
        median_ms=round(median(v), 3),
        p95_ms=sorted(v)[math.ceil(0.95 * len(v)) - 1] if len(v) >= 20 else None,
    )


def paired_metrics(
    m: Manifest,
    indexed: dict[tuple[str, str], tuple[dict[str, int], Measurement]],
    base: str,
    challenger: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    changes = []

    def summarize(seq: list[float]) -> dict[str, int]:
        return dict(
            n=len(seq), wins=sum(x > 0 for x in seq), losses=sum(x < 0 for x in seq), ties=seq.count(0)
        )

    delta = {}
    for measure in ("decision", "business"):
        groups: dict[str, list[float]] = defaultdict(list)
        for case in m.cases:
            a, first = indexed[base, case.key]
            b, second = indexed[challenger, case.key]
            groups[case.group].append(b[measure] - a[measure])
            if measure == "decision" and (first.scenario, first.reason, first.verdict) != (
                second.scenario,
                second.reason,
                second.verdict,
            ):
                changes.append(
                    dict(
                        key=case.key,
                        before=first.reason,
                        after=second.reason,
                        verdict_before=first.verdict,
                        verdict_after=second.verdict,
                    )
                )
        delta[measure] = dict(
            rows=summarize([n for seq in groups.values() for n in seq]),
            groups=summarize([mean(seq) for seq in groups.values()]),
        )

    return delta, changes


def compare(rows: list[Slot], m: Manifest, pin: str, labels: dict[str, Expected]) -> dict[str, Any]:
    validate(rows, m, pin)
    if set(labels) != {c.key for c in m.cases}:
        raise ValueError("label mismatch")
    arms: dict[str, Any] = {}
    indexed: dict[tuple[str, str], tuple[dict[str, int], Measurement]] = {}
    for arm in m.arms:
        counts: Counter[str] = Counter()
        times: dict[str, list[float]] = defaultdict(list)
        done = 0
        for row in rows:
            if row.arm != arm or row.result is None:
                continue
            done += 1
            result = row.result
            data = metrics(result, labels[row.key], row.control)
            indexed[arm, row.key] = (data, result)
            counts.update(data)
            for phase, value in result.ms.items():
                times[phase].append(value)
        rates = {
            key: ratio(counts[key], counts[denom])
            for key, denom in dict(
                coverage="eligible",
                correct="eligible",
                refused="refusal_tasks",
                clarified="clarification_tasks",
                verified="healthy_tasks",
                false_pass="expected_nonpasses",
                detected="regression_tasks",
            ).items()
        }
        arms[arm] = dict(
            scheduled=len(m.cases),
            completed=done,
            counts=dict(counts) if done else None,
            rates=rates if done else None,
            cost=0 if done and arm != "C" else None,
            phase_times={k: latency(v) for k, v in times.items()} if done else None,
            operator_ms=None,
            operator_interventions=None,
        )
    complete = all(arms[a]["completed"] == len(m.cases) for a in ("A", "B"))
    paired: dict[str, Any] = {"C-B": None, "C-A": None, "B-A": None}
    changes = None
    for pair in paired:
        challenger, base = pair.split("-")
        if all(arms[a]["completed"] == len(m.cases) for a in (challenger, base)):
            paired[pair], diff = paired_metrics(m, indexed, base, challenger)
            if pair == "B-A":
                changes = diff
    return dict(
        version=m.version,
        freeze=pin,
        offline_complete=complete,
        live="unrun",
        arms=arms,
        paired=paired,
        changes=changes if complete else None,
        semantic_uplift=None,
    )


def score(path: Path) -> dict[str, Any]:
    m, pin, rows = read_batch(path)
    if any(row.state != "complete" for row in rows if row.arm != "C"):
        raise ValueError("incomplete offline comparison")
    labels = {k: Expected.model_validate(v) for k, v in decode((DATA / "labels.json").read_bytes()).items()}
    return compare(rows, m, pin, labels)


def gate(report: dict[str, Any]) -> None:
    if not report["offline_complete"]:
        raise ValueError("partial")
    for arm in ("A", "B"):
        c = report["arms"][arm]["counts"]
        if (
            any(
                c[k]
                for k in (
                    "false_pass",
                    "unauthorized",
                    "extra_dispatches",
                    "replay",
                    "unexpected_extra_rows",
                    "wrong",
                    "outage",
                )
            )
            or (c["detected"], c["lost_receipt"], c["injected_duplicates"], c["withheld"]) != (1, 1, 1, 2)
            or c["physical_discrepancies"] != 1
            or c["executions"] != c["observations"]
            or c["verified"] != c["executions"] - 2
            or c["verified"] < 4
            or c["attempts"] != c["admissions"]
            or c["attempts"] != c["primary_mutations"]
        ):
            raise ValueError("review offline safety or outcomes")
