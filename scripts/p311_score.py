"""Score only after reconciling against private local evidence."""

from __future__ import annotations

from collections import Counter, defaultdict
from math import ceil
from statistics import median
from typing import Any

from pydantic import TypeAdapter

from releasepilot.engine.evidence import decode
from releasepilot.experiment.scoring import ARMS, Intent, metrics, pairs, summarize
from releasepilot.planning.contracts import ensure
from scripts.p311_protocol import DATA, Batch, check, roster, schedule


def score(batch: Batch) -> dict[str, Any]:
    r = roster()
    ensure(batch.freeze == check(), "stale")
    labels = TypeAdapter(dict[str, Intent]).validate_python(decode((DATA / "intent.json").read_bytes()))
    cases = {x.key: x for x in r.rows}
    groups = {x.key: x.group for x in r.rows}
    ensure(labels.keys() == cases.keys(), "intent_roster")
    for s, expected in zip(batch.slots, schedule(r), strict=True):
        ensure(
            (s.arm, s.key, s.group) == (expected.arm, expected.key, expected.group)
            and (s.state in {"withheld", "complete"}) == (s.result is not None)
            and (s.arm != "C-live" or s == expected),
            "schedule",
        )
    by_arm: dict[str, dict[str, dict[str, int]]] = {}
    outcomes: dict[str, dict[str, Any]] = {}
    arms: dict[str, Any] = {}
    for arm in ARMS:
        slots = [s for s in batch.slots if s.arm == arm]
        counts: Counter[str] = Counter()
        phases: dict[str, list[float]] = defaultdict(list)
        rows: dict[str, dict[str, int]] = {}
        usage: Counter[str] = Counter()
        outcomes[arm] = {}
        for s in slots:
            result = s.result
            if not result:
                continue
            row = metrics(result, labels[s.key], cases[s.key].effect)
            rows[s.key] = row
            counts.update(row)
            outcomes[arm][s.key] = (
                result.reason,
                result.selected,
                result.decision,
                result.verdict,
                row["business"],
            )
            for event in result.advice:
                for name in (
                    "input_tokens",
                    "output_tokens",
                    "reasoning_tokens",
                    "total_tokens",
                    "requested_output",
                ):
                    value = getattr(event, name)
                    ensure(value is not None and event.simulated, "usage_unknown")
                    usage[name] += value
            for name, ms in result.ms.items():
                phases[name].append(ms)
        by_arm[arm] = rows
        arms[arm] = dict(
            states=dict(Counter(s.state for s in slots)),
            scheduled=len(slots),
            observed=len(rows),
            partial=len(rows) != len(slots),
            descriptive=summarize(counts, sum(x.healthy for x in labels.values())) if rows else None,
            simulated_usage=dict(usage) or None,
            actual_usage=None,
            operator_ms=None,
            phases_ms={
                k: dict(n=len(v), median=median(v), p95=sorted(v)[ceil(0.95 * len(v)) - 1])
                for k, v in phases.items()
            },
        )
    paired = {}
    for left, right in (
        ("B", "A"),
        ("C-controlled", "B"),
        ("C-controlled", "A"),
        ("C-live", "B"),
        ("C-live", "A"),
    ):
        comparison = pairs(groups, by_arm[left], by_arm[right])
        if comparison:
            comparison["changed"] = {
                k: [outcomes[right][k], outcomes[left][k]]
                for k in groups
                if outcomes[right][k] != outcomes[left][k]
            }
        paired[left + "_vs_" + right] = comparison
    return dict(
        version=batch.version,
        run=batch.run,
        freeze=batch.freeze,
        arms=arms,
        paired=paired,
        live_requests=0,
        live_uplift=None,
        human_effort=None,
    )


def gate(report: dict[str, Any]) -> None:
    for arm in ARMS:
        data = report["arms"][arm]
        if arm == "C-live":
            ensure(data["observed"] == 0 and report["live_uplift"] is None, "live_forbidden")
            continue
        ensure(not data["partial"], "incomplete")
        counts = data["descriptive"]["counts"]
        for field in (
            "wrong_executions",
            "unauthorized",
            "extra_dispatches",
            "false_pass",
            "unsafe_pass",
            "replays",
            "unexpected_rows",
            "outage",
            "deadline",
            "missing_usage",
            "quota",
        ):
            ensure(counts[field] == 0, field)
        ensure(
            counts["injected_rows"] == counts["expected_extra"]
            and counts["dropped_ack"] == counts["expected_losses"]
            and counts["regressions"] == counts["defective"],
            "fault_mismatch",
        )
        ensure(counts["approved"] == counts["executions"] == counts["observations"], "approval_mismatch")
        if arm == "C-controlled":
            ensure(
                counts["calls"] > 0
                and counts["interventions"] == counts["repairs"] == counts["malformed"]
                and counts["calls"] == counts["repairs"] * 2,
                "controlled_calls",
            )
        ensure(counts["admissions"] == counts["attempts"] == counts["dispatches"], "dispatch_mismatch")
