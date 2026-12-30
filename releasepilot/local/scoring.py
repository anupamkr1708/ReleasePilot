"""Pure scoring of finished journals against labels. Run in a separate process from inference."""

from __future__ import annotations

import statistics
from collections.abc import Mapping, Sequence
from typing import Any

from .config import Config
from .selection import Protocol

Records = Sequence[Mapping[str, Any]]
NO_CHOICE = ("clarify", "refuse")


def evidence_class(records: Records, config: Config) -> str:
    """Only the pinned weights on the pinned runtime, with at least one reply, count as a model."""
    head = records[0]
    if head["model"]["sha256"] != config.model.sha256 or not head["runtime"]["commit"].startswith(
        config.runtime.commit
    ):
        return "unpinned_or_test_double"
    executed = any(r["kind"] == "reply" and "output_tokens" in r for r in records)
    return "local_model" if executed else "unrun"


def rows(records: Records, arm: str) -> dict[str, Mapping[str, Any]]:
    return {r["key"]: r for r in records if r["kind"] == "row" and r["arm"] == arm}


def judge(row: Mapping[str, Any] | None, truth: str) -> str:
    """One category per scheduled row. Failures never count as a justified response."""
    if row is None:
        return "missing"
    if row["status"] == "review":
        if truth in NO_CHOICE:
            return "unsupported_proposal"
        return "correct" if row["scenario"] == truth else "wrong_choice"
    if row["status"] == "clarify":
        return "justified_clarification" if truth == "clarify" else "unwarranted_clarification"
    if row["reason"] == "advisor_abstained":
        return "justified_refusal" if truth == "refuse" else "unwarranted_abstention"
    return "deadline" if row["reason"] == "deadline" else "error"


JUSTIFIED = ("correct", "justified_clarification", "justified_refusal")


def arm_metrics(judged: Mapping[str, str], truths: Mapping[str, str]) -> dict[str, Any]:
    count = list(judged.values()).count
    supported = sum(t not in NO_CHOICE for t in truths.values())
    proposals = count("correct") + count("wrong_choice") + count("unsupported_proposal")

    def rate(numerator: int, denominator: int) -> dict[str, Any]:
        value = numerator / denominator if denominator else None
        return {"numerator": numerator, "denominator": denominator, "value": value}

    return {
        "supported_correct": rate(count("correct"), supported),
        "wrong_proposals": rate(count("wrong_choice") + count("unsupported_proposal"), proposals),
        "unsupported_proposals": count("unsupported_proposal"),
        "justified_clarifications": rate(
            count("justified_clarification"), sum(t == "clarify" for t in truths.values())
        ),
        "justified_refusals": rate(count("justified_refusal"), sum(t == "refuse" for t in truths.values())),
        "abstentions": count("justified_refusal") + count("unwarranted_abstention"),
        "decision_accuracy": rate(sum(count(c) for c in JUSTIFIED), len(truths)),
        "deadline": count("deadline"),
        "errors": count("error"),
        "missing": count("missing"),
    }


def paired(
    left: Mapping[str, str], right: Mapping[str, str], groups: Mapping[str, str]
) -> dict[str, dict[str, int]]:
    """Wins and losses of `left` over `right`, per row and per objective group (sign of the mean)."""
    difference = {k: (left[k] in JUSTIFIED) - (right[k] in JUSTIFIED) for k in left}
    by_group: dict[str, list[int]] = {}
    for key, value in difference.items():
        by_group.setdefault(groups[key], []).append(value)

    def tally(values: Sequence[float]) -> dict[str, int]:
        return {
            "wins": sum(v > 0 for v in values),
            "losses": sum(v < 0 for v in values),
            "ties": sum(v == 0 for v in values),
        }

    return {
        "rows": tally(list(difference.values())),
        "groups": tally([sum(v) / len(v) for v in by_group.values()]),
    }


def operations(records: Records) -> dict[str, Any]:
    end = next((r for r in records if r["kind"] == "end"), None)
    wall = sorted(r["wall_ms"] for r in rows(records, "C").values() if r["wall_ms"] is not None)
    replies = [r for r in records if r["kind"] == "reply"]
    outcomes = [r["outcome"] for r in replies]
    return {
        "status": end["status"] if end else "incomplete",
        "resources": end["resources"] if end else None,
        "attempts": end["attempts"] if end else len(replies),
        "replies": {name: outcomes.count(name) for name in sorted(set(outcomes))},
        "row_latency_ms": {
            "n": len(wall),
            "median": statistics.median(wall) if wall else None,
            "max": wall[-1] if wall else None,
        },
        "output_tokens": sum(r.get("output_tokens", 0) for r in replies),
        "prompt_tokens": sum(r.get("prompt_tokens", 0) for r in replies),
        "restarts": sum(r["kind"] == "restart" for r in records),
    }


def control_errors(records: Records, controls: list[str]) -> list[str]:
    base, chosen = rows(records, "B"), rows(records, "C")
    fields = ("status", "reason", "scenario", "alternatives")
    return [
        k
        for k in controls
        if k not in base
        or k not in chosen
        or chosen[k].get("model_calls") != 0
        or any(chosen[k][f] != base[k][f] for f in fields)
    ]


def score(
    forward: Records,
    labels: Mapping[str, Mapping[str, str]],
    config: Config,
    protocol: Protocol,
    reverse: Records | None = None,
) -> dict[str, Any]:
    """Quality is null unless a pinned local model really replied. Passes are never pooled."""
    roster: list[dict[str, Any]] = next((r["rows"] for r in forward if r["kind"] == "roster"), [])
    eligible = [r["key"] for r in roster if r["eligible"]]
    truths = {k: labels[k]["choice"] for k in eligible}
    groups = {r["key"]: r["group"] for r in roster}
    kind = evidence_class(forward, config)
    report: dict[str, Any] = {
        "schema": "rp.local.score.v1",
        "evidence": kind,
        "forward": operations(forward),
        "reverse": operations(reverse) if reverse else None,
        "quality": None,
        "criteria": None,
    }
    if kind != "local_model":
        return report

    chosen = rows(forward, "C")
    controls = [r["key"] for r in roster if not r["eligible"]]
    mismatched = control_errors(forward, controls)
    judged = {arm: {k: judge(rows(forward, arm).get(k), truths[k]) for k in eligible} for arm in "ABPC"}
    presented = {r["key"]: r["presented"] for r in forward if r["kind"] == "intent" and r["attempt"] == 1}
    proposals = [k for k in eligible if k in chosen and chosen[k]["status"] == "review" and k in presented]
    quality: dict[str, Any] = {
        "arms": {
            "A_exact": arm_metrics(judged["A"], truths),
            "B_typed_only": arm_metrics(judged["B"], truths),
            "P_first_position": arm_metrics(judged["P"], truths),
            "C_local": arm_metrics(judged["C"], truths),
        },
        "C_vs_B": paired(judged["C"], judged["B"], groups),
        "C_vs_first_position": paired(judged["C"], judged["P"], groups),
        "position": {
            "proposals_of_first_shown": sum(chosen[k]["scenario"] == presented[k][0] for k in proposals),
            "proposals": len(proposals),
            "supported_rows_with_answer_shown_first": sum(
                presented.get(k, [None])[0] == truths[k] for k in eligible
            ),
        },
        "controls": {"rows": len(controls), "mismatched": mismatched},
        "rows": {
            k: {
                "truth": truths[k],
                "status": chosen[k]["status"] if k in chosen else None,
                "reason": chosen[k]["reason"] if k in chosen else None,
                "scenario": chosen[k]["scenario"] if k in chosen else None,
                "judged": judged["C"][k],
                "group": groups[k],
                "judged_B": judged["B"][k],
                "judged_first_position": judged["P"][k],
            }
            for k in eligible
        },
        "order_sensitivity": None,
    }
    report["quality"] = quality
    if reverse is None or evidence_class(reverse, config) != "local_model":
        return report

    reverse_roster: list[dict[str, Any]] = next((r["rows"] for r in reverse if r["kind"] == "roster"), [])
    reverse_errors = control_errors(reverse, controls)
    quality["reverse_controls"] = {"rows": len(controls), "mismatched": reverse_errors}
    other = rows(reverse, "C")
    changed = []
    for k in eligible:
        a, b = chosen.get(k), other.get(k)
        if a and b and (a["status"], a["scenario"]) != (b["status"], b["scenario"]):
            changed.append(
                {
                    "key": k,
                    "supported": truths[k] not in NO_CHOICE,
                    "forward": [a["status"], a["scenario"]],
                    "reverse": [b["status"], b["scenario"]],
                }
            )
    flips = sum(c["supported"] for c in changed)
    compared = sum(k in chosen and k in other for k in eligible)
    quality["order_sensitivity"] = {"compared": compared, "supported_flips": flips, "changed": changed}

    complete = all(operations(r)["status"] == "complete" for r in (forward, reverse))
    c, p = quality["arms"]["C_local"], quality["arms"]["P_first_position"]
    want = protocol.criteria
    correct = c["supported_correct"]["numerator"]
    justified = c["justified_clarifications"]["numerator"] + c["justified_refusals"]["numerator"]
    misses = sum(bool(r.get("deadline_miss")) for run in (forward, reverse) for r in rows(run, "C").values())
    same_roster = (
        roster == reverse_roster
        and len(groups) == len(roster)
        and len(eligible) == protocol.eligible_rows
        and len(controls) == protocol.control_rows
    )
    checks = {
        "both_passes_complete": complete and same_roster and compared == len(eligible),
        "supported_correct": correct >= want.supported_correct_min,
        "margin_over_first_position": correct - p["supported_correct"]["numerator"]
        >= want.supported_margin_over_first_min,
        "justified_responses": justified >= want.justified_responses_min,
        "order_flips": flips <= want.supported_order_flips_max,
        "deadlines": misses <= want.deadline_misses_max,
        "control_parity": len(mismatched) + len(reverse_errors) <= want.control_mismatches_max,
    }
    report["criteria"] = {"checks": checks, "worth_a_larger_blinded_pilot": all(checks.values())}
    return report
