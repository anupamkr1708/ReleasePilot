"""Reviewable public projections. No profile, step or credential enters a model message."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..engine.errors import Refused
from ..engine.permissions import arguments, digest
from ..engine.spec import Identifier, Sha256, Target, load


class Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, allow_inf_nan=False)


Public = Annotated[str, Field(min_length=3, max_length=220, pattern=r"^[A-Za-z0-9][A-Za-z0-9 ,?'-]*$")]
Value = (
    Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9 _-]{0,39}$")]
    | Annotated[int, Field(ge=-1000000, le=1000000)]
)


class Fact(Strict):
    name: Identifier
    value: Value


class Preference(Strict):
    name: Identifier
    direction: Literal["min", "max"]


class Card(Strict):
    scenario: Identifier
    description: Public
    facts: tuple[Fact, ...] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def unique(self) -> Self:
        if len({f.name for f in self.facts}) != len(self.facts):
            raise ValueError("duplicate descriptor")
        return self

    def values(self) -> dict[str, str | int]:
        return {f.name: f.value for f in self.facts}


class Scope(Strict):
    version: Literal["rp.catalog.1"]
    target: Identifier
    operation: Identifier
    effect: Literal["test_write", "read_only"]
    cards: tuple[Card, ...] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def coherent(self) -> Self:
        if len({c.scenario for c in self.cards}) != len(self.cards):
            raise ValueError("duplicate choice")
        kinds = [{f.name: type(f.value) for f in c.facts} for c in self.cards]
        if any(k != kinds[0] for k in kinds):
            raise ValueError("inconsistent fact schema")
        return self


class Goal(Strict):
    target: Identifier
    operation: Identifier
    effect: Literal["test_write", "read_only"]
    facts: tuple[Fact, ...] = Field(default=(), max_length=8)
    prefer: tuple[Preference, ...] = Field(default=(), max_length=3)
    objective: Public | None = None
    scenario: Identifier | None = None

    @model_validator(mode="after")
    def forms(self) -> Self:
        if sum((bool(self.prefer), bool(self.objective), bool(self.scenario))) > 1:
            raise ValueError("choose one request form")
        if len({p.name for p in self.prefer}) != len(self.prefer):
            raise ValueError("duplicate priority")
        return self


class Entry(Strict):
    card: Card
    scenario_sha: Sha256
    arguments_sha: Sha256


class Catalog(Strict):
    scope: Scope
    contract: Sha256
    generation: Identifier
    entries: tuple[Entry, ...] = Field(min_length=1, max_length=8)

    @property
    def pin(self) -> str:
        return digest(self.model_dump(mode="json"))

    def entry(self, sid: str) -> Entry:
        return next(x for x in self.entries if x.card.scenario == sid)


def ensure(ok: bool, code: str) -> None:
    if not ok:
        raise Refused(code, "planning boundary refused")


def compile_catalog(target: Target, scope: Scope) -> Catalog:
    """Explicitly reviewed metadata can describe alternatives but cannot provide engine values."""
    info = target.profile.target
    ensure(
        info.id == scope.target and info.environment == "local" and scope.effect in info.allowed_effects,
        "scope_denied",
    )
    entries = []
    for card in scope.cards:
        sc = target.scenario(card.scenario)
        ensure(sc.has_side_effect == (scope.effect == "test_write"), "effect_mismatch")
        payload = sc.mutation.payload if sc.mutation else {}
        # The reserved correlation slot is part of the contract, never a planner-supplied value.
        vals = arguments(sc, "{correlation_id}", payload)
        for f in card.facts:
            if f.name in vals:
                ensure(vals[f.name] == f.value, "contradictory_descriptor")
            elif f.name in sc.inputs:
                ensure(sc.inputs[f.name] == f.value, "contradictory_descriptor")
        entries.append(
            Entry(
                card=card,
                scenario_sha=target.scenario_digests[sc.id],
                arguments_sha=digest([sc.inputs, vals]),
            )
        )
    return Catalog(scope=scope, contract=target.sha256, generation=info.instance, entries=tuple(entries))


def current(path: Path, catalog: Catalog, pin: str) -> Target:
    target = load(path)
    ensure(catalog.pin == pin and compile_catalog(target, catalog.scope) == catalog, "stale_catalog")
    return target


class Limits(Strict):
    seconds: float = Field(default=12, gt=0, le=30)
    calls: int = Field(default=2, ge=0, le=2)
    transitions: int = Field(default=10, ge=1, le=12)


class Selection(Strict):
    decision: Literal["propose", "clarify", "abstain"]
    ranking: tuple[Identifier, ...] = Field(max_length=8)

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if bool(self.ranking) != (self.decision == "propose") or len(set(self.ranking)) != len(self.ranking):
            raise ValueError("invalid order")
        return self


class Proposal(Strict):
    version: Literal["rp.proposal.1"] = "rp.proposal.1"
    catalog: Sha256
    contract: Sha256
    goal: Sha256
    target: Identifier
    generation: Identifier
    scenario: Identifier
    scenario_sha: Sha256
    arguments_sha: Sha256
    effect: Literal["test_write", "read_only"]

    @property
    def pin(self) -> str:
        return digest(self.model_dump(mode="json"))


def bind(c: Catalog, g: Goal, sid: str) -> Proposal:
    item = c.entry(sid)
    return Proposal(
        catalog=c.pin,
        contract=c.contract,
        goal=digest(g.model_dump(mode="json")),
        target=c.scope.target,
        generation=c.generation,
        scenario=sid,
        scenario_sha=item.scenario_sha,
        arguments_sha=item.arguments_sha,
        effect=c.scope.effect,
    )


class Event(Strict):
    phase: Literal[
        "intake",
        "eligible",
        "rank",
        "ask",
        "validate",
        "clarify",
        "review",
        "stop",
        "journal",
        "execute",
        "assess",
        "report",
    ]
    code: Identifier
    ms: float = Field(ge=0)


class Plan(Strict):
    status: Literal["review", "clarify", "abstain"]
    reason: Identifier
    proposal: Proposal | None = None
    alternatives: tuple[Identifier, ...] = ()
    question: str | None = Field(default=None, max_length=2400)
    events: tuple[Event, ...] = Field(max_length=12)
    elapsed_ms: float = Field(ge=0)
    calls: int = Field(ge=0, le=2)
    tokens: int | None
    cost: float | None
    source: Literal["offline", "controlled", "groq"]
    clarified: bool = False
    request: Sha256
    catalog: Sha256
    limits: Limits


def public_pin(catalog: Catalog, goal: Goal) -> str:
    """An operator must review the exact public text and fields before live egress."""
    return digest([catalog.pin, goal.model_dump(mode="json")])


def public_text(text: str) -> None:
    # Syntax is deliberately small. Classification as public is a separate operator decision.
    ensure(not re.search(r"\S{41}|[A-Za-z0-9_-]{32,}", text), "unsafe_public_text")
