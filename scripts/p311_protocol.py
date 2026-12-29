"""Typed frozen schedule and local operator boundary for rp.isolated.v1."""

from __future__ import annotations

import hashlib
import random
import time
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from releasepilot.engine.evidence import decode
from releasepilot.engine.permissions import digest
from releasepilot.engine.spec import Identifier, Sha256, load
from releasepilot.experiment.ipc import Configuration, Frame, Mode, Transport
from releasepilot.experiment.scoring import ARMS, Arm, Attempt, Effect, Observation
from releasepilot.planning.contracts import (
    Catalog,
    Goal,
    Limits,
    Plan,
    Scope,
    Strict,
    compile_catalog,
    current,
    ensure,
)
from releasepilot.planning.graph import preview
from releasepilot.semantic.boundary import Permit, controlled, review
from releasepilot.semantic.ledger import Budget, Ledger
from scripts import p3_evaluate as p3
from scripts import p31_protocol as old

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "eval/isolated"
PIN = DATA / "freeze.json"
VERSION = "rp.isolated.v1"


class Case(Strict):
    key: Identifier
    group: Identifier
    category: Identifier
    goal: Goal
    oracle: Literal["registration", "accession"]
    effect: Effect
    fault: Literal["", "lost", "duplicate"]
    reverse: bool

    @model_validator(mode="after")
    def coherent(self) -> Case:
        if (
            self.goal.effect != self.effect.kind
            or self.effect.drop_ack != (self.fault == "lost")
            or bool(self.effect.extra_secondary) != (self.fault == "duplicate")
        ):
            raise ValueError("effect mismatch")
        return self

    def fixture(self) -> dict[str, object]:
        return dict(goal=self.goal.model_dump(mode="json"), reverse=self.reverse, fault=self.fault)


class Roster(Strict):
    version: Literal["rp.isolated.v1"]
    seed: int
    repeat: Literal[1]
    seconds: float = Field(gt=0, le=12)
    output: Literal[192]
    per_row: Literal[2]
    rows: tuple[Case, ...] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def unique(self) -> Roster:
        if len({x.key for x in self.rows}) != len(self.rows):
            raise ValueError("duplicate objective")
        return self


class ScopeReview(Strict):
    scope: Sha256
    allowed: tuple[Identifier, ...]


class Policy(Strict):
    catalogs: dict[Identifier, ScopeReview]
    withheld_requests: tuple[Sha256, ...]


class Slot(Strict):
    arm: Arm
    key: Identifier
    group: Identifier
    repeat: Literal[1] = 1
    state: Literal["unrun", "pending", "withheld", "incomplete", "uncertain", "complete"] = "unrun"
    receipt: Sha256 | None = None
    result: Observation | None = None


class Batch(Strict):
    version: Literal["rp.isolated.v1"] = "rp.isolated.v1"
    run: Sha256
    freeze: Sha256
    slots: tuple[Slot, ...] = Field(min_length=1)


def fingerprints() -> dict[str, str]:
    files = [DATA / name for name in ("roster.json", "intent.json", "synthetic-policy.json")]
    files.extend(
        [
            old.PIN,
            ROOT / "scripts/p3_evaluate.py",
            ROOT / "releasepilot/model.py",
            ROOT / "config/local.toml",
            ROOT / "uv.lock",
            ROOT / "package-lock.json",
            *ROOT.glob("releasepilot/experiment/*.py"),
            *ROOT.glob("scripts/p311_*.py"),
        ]
    )
    return {p.relative_to(ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(files)}


def check() -> str:
    ensure(old.check() == "897e9f06b37312f08f324b715f92f19f038c55f1917f4bb06ed04e9f8bfc6958", "prior_drift")
    data = PIN.read_bytes()
    ensure(decode(data) == fingerprints(), "experiment_drift")
    return hashlib.sha256(data).hexdigest()


def roster() -> Roster:
    return Roster.model_validate_json((DATA / "roster.json").read_bytes())


def schedule(r: Roster) -> tuple[Slot, ...]:
    arms = list(ARMS)
    random.Random(r.seed).shuffle(arms)
    return tuple(
        Slot(key=row.key, group=row.group, arm=arms[(index + i) % len(arms)])
        for index, row in enumerate(r.rows)
        for i in range(len(arms))
    )


def static(case: Case) -> tuple[Path, Catalog]:
    inputs: Callable[[dict[str, object]], tuple[Goal, Scope, Path]] = p3.inputs
    _, scope, folder = inputs(case.fixture())
    path = folder / "profile.json"
    return path, compile_catalog(load(path), scope)


_computed: dict[str, Budget] = {}


async def budget() -> Budget:
    pin = check()
    if pin in _computed:
        return _computed[pin]
    r = roster()
    keys = []
    for row in r.rows:
        path, c = static(row)
        plan = await preview(path, c, row.goal, review=c.pin, limits=Limits(seconds=r.seconds))
        ensure(plan.reason not in {"deadline", "transition_limit"}, "dry_run_incomplete")
        if plan.reason == "intent_unresolved" and len(plan.alternatives) > 1:
            keys.append(row.key)
    result = Budget(
        experiment=r.version,
        freeze=pin,
        rows=tuple(keys),
        max_requests=len(keys) * r.per_row,
        per_row=r.per_row,
        output=r.output,
        seconds=r.seconds,
    )

    ensure(check() == pin, "drift")
    _computed[pin] = result
    return result


class Decision(Strict):
    pin: Sha256
    authority: Literal["operator", "synthetic"]
    action: Literal["accept", "reject"]


class Operator:
    """Review scope before planning. Explicitly confirm one proposed digest after planning."""

    def __init__(self, case: Case, catalog: Catalog):
        policy = Policy.model_validate_json((DATA / "synthetic-policy.json").read_bytes())
        reference = policy.catalogs[case.goal.target]
        original = catalog.scope.model_dump(mode="json")
        if case.reverse:
            original["cards"].reverse()
        ensure(digest(original) == reference.scope, "unreviewed_scope")
        self.catalog = catalog.pin
        self.withheld = (
            digest(case.goal.model_dump(mode="json", exclude_defaults=True)) in policy.withheld_requests
        )
        self.allowed = reference.allowed

    def decide(self, plan: Plan, *, confirmed: str, accept: bool, synthetic: bool) -> Decision:
        p = plan.proposal
        if p is None or p.pin != confirmed or p.catalog != self.catalog:
            raise ValueError("review mismatch")
        allowed = accept and not self.withheld and p.scenario in self.allowed
        return Decision(
            pin=p.pin,
            authority="synthetic" if synthetic else "operator",
            action="accept" if allowed else "reject",
        )


def consent(catalog: Catalog, case: Case, b: Budget) -> Permit:
    _, expected = static(case)
    ensure(
        catalog.entries == expected.entries
        and catalog.scope == expected.scope
        and b.freeze == check()
        and case in roster().rows,
        "unreviewed_projection",
    )
    return review(catalog, case.goal, b, case.key)[0]


async def plan_for(
    path: Path,
    catalog: Catalog,
    case: Case,
    arm: Arm,
    book: Ledger,
    permit: Permit | None,
    confirm: Callable[[], str],
    *,
    mode: Mode = "repair",
) -> tuple[Plan, tuple[Attempt, ...]]:
    ensure(arm != "C-live", "live_disabled")
    b = book.budget
    ensure(b == await budget() and case in roster().rows, "budget_scope")
    if arm != "C-controlled" or case.key not in b.rows:
        ensure(permit is None, "unexpected_consent")
        result = await preview(
            path,
            catalog,
            case.goal,
            review=catalog.pin,
            arm="exact" if arm == "A" else "graph",
            limits=Limits(seconds=b.seconds, calls=b.per_row),
        )
        return result, ()
    if permit is None or permit != consent(catalog, case, b):
        raise ValueError("explicit projection review required")
    deadline = time.perf_counter() + b.seconds

    def valid() -> bool:
        current(path, catalog, permit.catalog)
        return check() == b.freeze and confirm() == permit.pin and time.perf_counter() < deadline

    transport = Transport(mode, deadline, valid)
    result = await controlled(path, catalog, case.goal, book, permit, confirm, transport)
    if result.proposal:
        ensure(valid(), "revoked")
    return result, tuple(transport.events)


def schemas() -> dict[str, object]:
    return {
        m.__name__: m.model_json_schema()
        for m in (Batch, Roster, Policy, Decision, Permit, Configuration, Frame, Budget)
    }
