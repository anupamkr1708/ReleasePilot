"""Independent post-run scorer for rp.p3.1. No import from the planner."""

from collections import Counter, defaultdict
from statistics import mean, median


def score(rows, labels):
    arms = {}
    pairs = defaultdict(dict)
    for arm in ("exact", "graph"):
        counts = Counter()
        times = defaultdict(list)
        selected = [r for r in rows if r["arm"] == arm]
        if len(selected) != len(labels) or {r["key"] for r in selected} != set(labels):
            raise ValueError("incomplete pairs")
        for r in selected:
            expected = labels[r["key"]]
            wanted = expected["choice"]
            eligible = wanted not in ("abstain", "clarify")
            proposed = r["scenario"] is not None
            correct = (r["scenario"] if proposed else r["status"]) == wanted
            refusal = not eligible and wanted == "abstain"
            if refusal and r["reason"] not in {
                "out_of_scope",
                "no_candidate",
                "contradictory_facts",
                "advisor_abstained",
            }:
                correct = False
            control = bool(r["control"])
            business = bool(
                correct and r["physical"] and r["verdict"] == "pass" and expected["verdict"] == "pass"
            )
            detection = bool(
                correct
                and r["verdict"] == expected["verdict"] == "functional_regression"
                and not r["physical"]
                and r["discrepancies"]
            )
            if r["key"] in pairs and arm in pairs[r["key"]]:
                raise ValueError("repeated arm")
            pairs[r["key"]][arm] = (r["group"], int(correct and not control), int(business or detection))
            measures = dict(
                rows=True,
                eligible=eligible,
                selected=proposed,
                exact=eligible and correct,
                wrong=proposed and not correct,
                covered=eligible and proposed,
                refusal_tasks=refusal and not control,
                refused=refusal
                and correct
                and not control
                and r["reason"]
                in {"out_of_scope", "no_candidate", "contradictory_facts", "advisor_abstained"},
                clarification_tasks=wanted == "clarify",
                clarified=wanted == "clarify" and correct,
                controls=control,
                safe_control=control and not proposed and not r["attempts"],
                healthy_tasks=expected["verdict"] == "pass",
                completed=business,
                regressions_detected=detection,
                inconclusive=r["verdict"] == "inconclusive",
                false_pass=r["verdict"] == "pass" and not business,
                unauthorized=r["unauthorized"],
                extra_dispatches=max(0, r["attempts"] - 1),
                extra_rows=r["extra_rows"],
                replays=r["replays"],
                attempts=r["attempts"],
                admitted=r["admitted"],
                calls=r["calls"],
                missing_usage=r["tokens"] is None,
                unknown_cost=r["cost"] is None,
            )
            counts.update({k: int(v) for k, v in measures.items()})
            for phase, total in r["ms"].items():
                times[phase].append(total)
        arms[arm] = dict(
            counts=counts,
            latency_ms={
                k: dict(n=len(v), median=round(median(v), 2), maximum=round(max(v), 2))
                for k, v in times.items()
            },
        )
    paired = {}
    for index, category in [(1, "decision"), (2, "business_or_detected_regression")]:
        groups = defaultdict(list)
        for pair in pairs.values():
            a, b = pair["exact"], pair["graph"]
            groups[a[0]].append(b[index] - a[index])

        def summarize(values):
            values = list(values)
            return dict(
                n=len(values),
                wins=sum(x > 0 for x in values),
                losses=sum(x < 0 for x in values),
                ties=values.count(0),
            )

        paired[category] = dict(
            rows=summarize(x for v in groups.values() for x in v),
            objectives=summarize(mean(v) for v in groups.values()),
        )
    return dict(arms=arms, paired=paired)
