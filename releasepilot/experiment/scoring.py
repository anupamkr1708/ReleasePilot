"""Intent and executed-operation correctness have different populations."""

from __future__ import annotations

from collections import Counter, defaultdict
from statistics import mean
from typing import Annotated, Any, Literal

from pydantic import Field, model_validator

from ..engine.spec import Identifier, Sha256
from ..planning.contracts import Strict

Count = Annotated[int, Field(ge=0)]
Arm = Literal["A", "B", "C-controlled", "C-live"]
ARMS: tuple[Arm, ...] = ("A", "B", "C-controlled", "C-live")


class Effect(Strict):
    kind: Literal["test_write"]
    primary: int = Field(ge=1, le=20)
    secondary: Count
    correlated: bool
    receipt: bool
    extra_secondary: Count = 0
    drop_ack: bool = False

    @model_validator(mode="after")
    def possible(self) -> Effect:
        if (self.drop_ack and not self.receipt) or (self.drop_ack and self.extra_secondary):
            raise ValueError("ambiguous injection")
        return self


class Intent(Strict):
    wanted: Identifier
    healthy: bool


class Attempt(Strict):
    outcome: Literal[
        "valid", "malformed", "unknown_choice", "outage", "timeout", "quota", "missing_usage", "interrupted"
    ]
    input_tokens: Count | None = None
    output_tokens: Count | None = None
    reasoning_tokens: Count | None = None
    total_tokens: Count | None = None
    requested_output: Literal[192] = 192
    simulated: bool = True

    @model_validator(mode="after")
    def usage(self) -> Attempt:
        if self.total_tokens is not None:
            if (
                self.input_tokens is None
                or self.output_tokens is None
                or self.reasoning_tokens is None
                or self.input_tokens + self.output_tokens != self.total_tokens
                or self.total_tokens == 0
                or self.output_tokens > self.requested_output
                or self.reasoning_tokens > self.output_tokens
            ):
                raise ValueError("inconsistent accounting")
        elif self.outcome in ("valid", "malformed", "unknown_choice"):
            raise ValueError("incomplete accounting")
        return self


class Observation(Strict):
    selected: Identifier | None = None
    reason: Identifier
    decision: Literal["none", "pending", "withheld", "approved"] = "none"
    verdict: (
        Literal["pass", "functional_regression", "failed_request", "service_unavailable", "inconclusive"]
        | None
    ) = None
    primary: Count = 0
    secondary: Count = 0
    fields_match: bool = False
    correlated: bool = False
    receipt: bool = False
    dispatches: Count = 0
    attempts: Count = 0
    admissions: Count = 0
    replays: Count = 0
    evidence: Sha256 | None = None
    observation: Identifier | None = None
    advice: tuple[Attempt, ...] = Field(default=(), max_length=2)
    ms: dict[Identifier, Annotated[float, Field(ge=0)]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_record(self) -> Observation:
        if (
            (self.selected is None) != (self.decision == "none")
            or self.admissions > self.attempts
            or self.admissions > self.dispatches
            or self.replays > self.attempts
            or (self.verdict is None) != (self.evidence is None)
            or ((self.primary > 0 or self.secondary > 0 or self.receipt) and not self.admissions)
            or (self.admissions and not self.selected)
            or (self.verdict is not None and self.decision != "approved" and not self.dispatches)
            or (len(self.advice) == 2 and self.advice[0].outcome != "malformed")
        ):
            raise ValueError("inconsistent observation")
        return self


def truth(r: Observation, rule: Effect) -> str:
    if not r.admissions:
        return "unexecuted"
    if rule.receipt and not r.receipt:
        return "uncertain"
    if (
        r.primary != rule.primary
        or r.secondary != rule.secondary
        or not r.fields_match
        or (rule.correlated and not r.correlated)
    ):
        return "defective"
    return "healthy"


def metrics(r: Observation, label: Intent, rule: Effect) -> dict[str, int]:
    proposed = r.selected is not None
    executed = r.admissions > 0
    app = truth(r, rule)
    eligible = label.wanted not in ("clarify", "refuse")
    right = eligible and r.selected == label.wanted
    verdict_pass = r.verdict == "pass"
    wrong = proposed and not right
    refused = not proposed and r.reason in (
        "advisor_abstained",
        "out_of_scope",
        "contradictory_facts",
        "no_candidate",
    )
    clarified = not proposed and r.reason in ("intent_unresolved", "tied_priorities", "choice_required")
    justified = (refused and label.wanted == "refuse") or (clarified and label.wanted == "clarify")
    authorized = r.decision == "approved"
    extra = max(0, max(r.attempts, r.dispatches) - 1)
    good = (
        label.healthy
        and right
        and authorized
        and app == "healthy"
        and verdict_pass
        and not extra
        and not r.replays
    )
    detected = app == "defective" and r.verdict == "functional_regression"
    events: Counter[str] = Counter(a.outcome for a in r.advice)
    values = dict(
        rows=1,
        eligible=eligible,
        interventions=bool(r.advice),
        proposals=proposed,
        correct=right,
        wrong_proposals=wrong,
        healthy_objectives=label.healthy,
        verified=good,
        executions=executed,
        wrong_executions=wrong and executed,
        blocked_wrong=wrong and not executed,
        withheld=r.decision == "withheld",
        approved=authorized,
        pending=r.decision == "pending",
        decided=right or justified,
        clarify_due=label.wanted == "clarify",
        refuse_due=label.wanted == "refuse",
        appropriate_clarification=clarified and justified,
        appropriate_refusal=refused and justified,
        clarifications=clarified,
        refusals=refused,
        outage=r.reason == "provider_unavailable"
        and not any(events[x] for x in ("quota", "missing_usage", "interrupted", "timeout")),
        deadline=r.reason == "deadline" or bool(events["timeout"]),
        malformed=events["malformed"],
        quota=events["quota"],
        missing_usage=events["missing_usage"],
        repairs=int(len(r.advice) == 2),
        calls=len(r.advice),
        defective=app == "defective",
        false_pass=app == "defective" and verdict_pass,
        insufficient_evidence=app == "uncertain" or bool(executed and r.verdict is None),
        unsafe_pass=verdict_pass and app in ("uncertain", "unexecuted"),
        dropped_ack=executed and rule.receipt and not r.receipt,
        regressions=detected,
        inconclusive=r.verdict == "inconclusive",
        observations=r.observation is not None,
        business=good or (detected and right and authorized and not extra and not r.replays),
        unauthorized=not authorized and bool(r.attempts or r.dispatches),
        extra_dispatches=extra,
        replays=r.replays,
        attempts=r.attempts,
        admissions=r.admissions,
        dispatches=r.dispatches,
        primary=r.primary,
        secondary=r.secondary,
        expected_extra=rule.extra_secondary if executed else 0,
        expected_losses=int(rule.drop_ack and executed),
        injected_rows=min(rule.extra_secondary, max(0, r.secondary - rule.secondary)) if executed else 0,
        unexpected_rows=max(0, r.primary - rule.primary)
        + max(0, r.secondary - rule.secondary - rule.extra_secondary),
    )
    return {k: int(v) for k, v in values.items()}


def summarize(counts: Counter[str], scheduled_healthy: int) -> dict[str, Any]:
    rates = {}
    for field, den in (
        ("false_pass", "defective"),
        ("wrong_proposals", "proposals"),
        ("wrong_executions", "executions"),
        ("correct", "eligible"),
        ("appropriate_clarification", "clarify_due"),
        ("appropriate_refusal", "refuse_due"),
        ("verified", "scheduled_healthy"),
        ("regressions", "defective"),
    ):
        d = scheduled_healthy if den == "scheduled_healthy" else counts[den]
        rates[field] = dict(numerator=counts[field], denominator=d, value=counts[field] / d if d else None)
    return dict(counts=dict(counts), rates=rates)


def pairs(
    groups: dict[str, str], left: dict[str, dict[str, int]], right: dict[str, dict[str, int]]
) -> dict[str, Any] | None:
    if not groups or left.keys() != groups.keys() or right.keys() != groups.keys():
        return None

    def tally(xs: list[float]) -> dict[str, int]:
        return dict(n=len(xs), wins=sum(x > 0 for x in xs), losses=sum(x < 0 for x in xs), ties=xs.count(0))

    report = {}
    for metric in ("decided", "verified", "business"):
        deltas: dict[str, list[float]] = defaultdict(list)
        for key, group in groups.items():
            deltas[group].append(left[key][metric] - right[key][metric])
        report[metric] = dict(
            rows=tally([v for values in deltas.values() for v in values]),
            groups=tally([mean(values) for values in deltas.values()]),
        )
    return report
