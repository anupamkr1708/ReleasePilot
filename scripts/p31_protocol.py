"""Frozen development protocol. Labels are decoded only by the post-run scorer."""

from __future__ import annotations

import hashlib
import json
import random
from collections.abc import Callable
from itertools import permutations
from pathlib import Path
from typing import Annotated, Literal, cast

from pydantic import Field, model_validator

from releasepilot.engine.evidence import decode
from releasepilot.engine.spec import Identifier, Sha256, load
from releasepilot.planning.contracts import Catalog, Fact, Goal, Limits, Scope, Strict, compile_catalog
from releasepilot.planning.graph import preview
from releasepilot.semantic.ledger import Budget
from scripts import p3_evaluate as prior

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "eval/semantic"
PIN = DATA / "freeze.json"
Arm = Literal["A", "B", "C"]
Count = Annotated[int, Field(ge=0)]


def fingerprints() -> dict[str, str]:
    files = [
        DATA / "manifest.json",
        DATA / "labels.json",
        ROOT / "eval/p3/freeze.json",
        ROOT / "config/local.toml",
        ROOT / "releasepilot/model.py",
        ROOT / "scripts/p2_measure.py",
        ROOT / "uv.lock",
        ROOT / "package-lock.json",
        *ROOT.glob("scripts/p31_*.py"),
        *ROOT.glob("releasepilot/semantic/*.py"),
        *ROOT.glob("releasepilot/engine/*.py"),
        ROOT / "releasepilot/engine/paired.cjs",
    ]
    return {p.relative_to(ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(files)}


def check() -> str:
    check_prior: Callable[[], str] = prior.check
    if check_prior() != "cf126381552821f1ca589d3a73cee4937d84d103318ce0adb3b5589218582d73":
        raise ValueError("historical experiment drift")
    data = PIN.read_bytes()
    if decode(data) != fingerprints():
        raise ValueError("semantic experiment drift")
    return hashlib.sha256(data).hexdigest()


class Case(Strict):
    key: Identifier
    group: Identifier
    control: Literal["ordinary", "lost", "duplicate", "withheld"]
    category: Identifier
    goal: Goal
    reverse: bool

    def fixture(self) -> dict[str, object]:
        return dict(
            goal=self.goal.model_dump(mode="json"),
            reverse=self.reverse,
            fault=self.control if self.control in ("lost", "duplicate") else "",
        )


class Caps(Strict):
    seconds: float = Field(gt=0, le=12)
    calls: int = Field(ge=1, le=2)
    output: Literal[192]
    max_requests: int = Field(ge=1, le=200)


class Manifest(Strict):
    version: Literal["rp.semantic.dev.v1"]
    seed: int
    arms: tuple[Literal["A"], Literal["B"], Literal["C"]]
    repeats: Literal[1]
    limits: Caps
    cases: tuple[Case, ...] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def unique(self) -> Manifest:
        if len({x.key for x in self.cases}) != len(self.cases):
            raise ValueError("duplicate case")
        return self

    @property
    def planning(self) -> Limits:
        return Limits(seconds=self.limits.seconds, calls=self.limits.calls)


def manifest() -> Manifest:
    return Manifest.model_validate_json((DATA / "manifest.json").read_bytes())


def annotated(c: Catalog, path: Path) -> Catalog:
    # Both operations process one item. This reviewed fact gives an exact numeric tie.
    cards = tuple(
        card.model_copy(update={"facts": (*card.facts, Fact(name="batch", value=1))})
        for card in c.scope.cards
    )
    return compile_catalog(load(path), c.scope.model_copy(update={"cards": cards}))


def static(case: Case) -> tuple[Path, Catalog]:
    inputs: Callable[[dict[str, object]], tuple[Goal, Scope, Path]] = prior.inputs
    _, scope, folder = inputs(case.fixture())
    path = folder / "profile.json"
    return path, annotated(compile_catalog(load(path), scope), path)


async def budget() -> Budget:
    freeze = check()
    m = manifest()
    roster = []
    for case in m.cases:
        path, c = static(case)
        plan = await preview(path, c, case.goal, review=c.pin, limits=m.planning)
        if plan.reason == "intent_unresolved" and len(plan.alternatives) > 1:
            roster.append(case.key)
    if len(roster) * m.limits.calls != m.limits.max_requests:
        raise ValueError("review language cap")
    return Budget(
        experiment=m.version,
        freeze=freeze,
        rows=tuple(roster),
        max_requests=m.limits.max_requests,
        output=m.limits.output,
        per_row=m.limits.calls,
        seconds=m.limits.seconds,
    )


class Measurement(Strict):
    status: Literal["review", "clarify", "abstain"]
    reason: Identifier
    scenario: Identifier | None
    approval: Literal["none", "withheld", "synthetic", "operator"]
    verdict: Identifier | None
    observed: Identifier | None
    attempts: Count
    admitted: Count
    unauthorized: Count
    replays: Count
    physical: bool
    primary: Count
    secondary: Count
    discrepancies: Count
    calls: Count
    tokens: Count | None
    cost: float | None = Field(ge=0)
    ms: dict[Identifier, Annotated[float, Field(ge=0)]]

    @model_validator(mode="after")
    def consistent(self) -> Measurement:
        if (
            (self.status == "review") != (self.scenario is not None)
            or (self.scenario is None) != (self.approval == "none")
            or (self.verdict is not None) != (self.approval in ("synthetic", "operator"))
            or self.admitted > self.attempts
            or self.replays > self.attempts
            or (self.physical and self.primary != 1)
            or "planning" not in self.ms
        ):
            raise ValueError("inconsistent result")
        return self


class Slot(Strict):
    version: Literal["rp.semantic.dev.v1"]
    freeze: Sha256
    arm: Arm
    key: Identifier
    group: Identifier
    category: Identifier
    control: Identifier
    repeat: Literal[1]
    state: Literal["unrun", "incomplete", "complete"] = "unrun"
    result: Measurement | None = None


def schedule(m: Manifest, pin: str) -> list[Slot]:
    rng = random.Random(m.seed)
    orders = list(permutations(m.arms))
    rng.shuffle(orders)
    return [
        Slot(
            version=m.version,
            freeze=pin,
            arm=cast(Arm, arm),
            key=c.key,
            group=c.group,
            category=c.category,
            control=c.control,
            repeat=1,
        )
        for i, c in enumerate(m.cases)
        for arm in orders[i % len(orders)]
    ]


def validate(rows: list[Slot], m: Manifest, pin: str) -> None:
    expected = schedule(m, pin)
    if not expected or len(rows) != len(expected):
        raise ValueError("schedule length")
    for row, scheduled in zip(rows, expected, strict=True):
        if row.model_copy(update=dict(state="unrun", result=None)) != scheduled:
            raise ValueError("schedule mismatch")
        if (row.state == "complete") != (row.result is not None):
            raise ValueError("missing measurement")
        if row.arm == "C" and row.state != "unrun":
            raise ValueError("live arm must be unrun")
        if row.result:
            r = row.result
            if r.calls or r.cost != 0 or r.tokens != 0 or r.approval == "operator":
                raise ValueError("unapproved arm or provider")
            if r.scenario and (r.approval == "withheld") != (row.control == "withheld"):
                raise ValueError("approval scope")


def read_batch(path: Path) -> tuple[Manifest, str, list[Slot]]:
    raw = decode(path.read_bytes())
    m, pin = manifest(), check()
    if (
        set(raw) != {"manifest", "freeze", "schedule"}
        or raw["freeze"] != pin
        or raw["manifest"] != m.model_dump(mode="json")
    ):
        raise ValueError("wrong batch")
    rows = [Slot.model_validate_json(json.dumps(x)) for x in raw["schedule"]]
    validate(rows, m, pin)
    return m, pin, rows
