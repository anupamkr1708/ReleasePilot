"""An adviser for the existing P3 graph. Only the controlled protocol is enabled."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable
from importlib.metadata import version
from pathlib import Path
from typing import Literal, NoReturn, Protocol

from langsmith import tracing_context

from ..engine.errors import Refused
from ..engine.permissions import digest
from ..engine.spec import Identifier, Sha256
from ..planning.contracts import Catalog, Goal, Limits, Plan, Strict, current, ensure, public_pin
from ..planning.graph import candidates, parse, preview
from ..planning.provider import SYSTEM, Reply, prompt
from .ledger import Budget, Ledger


class Permit(Strict):
    experiment: str
    freeze: Sha256
    slot: Identifier
    repeat: Literal[1] = 1
    catalog: Sha256
    request: Sha256
    budget: Sha256
    instructions: Sha256
    projection: Sha256
    adapter: Sha256
    model: Literal["openai/gpt-oss-120b"] = "openai/gpt-oss-120b"
    temperature: Literal[0] = 0
    retries: Literal[0] = 0
    output: Literal[192] = 192
    response: Literal["json_object"] = "json_object"
    mode: Literal["controlled", "live"]

    @property
    def pin(self) -> str:
        return digest(self.model_dump(mode="json"))


def review(
    catalog: Catalog, goal: Goal, budget: Budget, slot: str, *, live: bool = False
) -> tuple[Permit, str]:
    ids = candidates(catalog, goal)
    if (
        not goal.objective
        or len(ids) < 2
        or slot not in budget.rows
        or sum(catalog.entry(i).card.description == goal.objective for i in ids) == 1
    ):
        raise Refused("ineligible", "no language request")
    ensure(budget.output == 192, "unreviewed_output")
    options = {f"option{i}": catalog.entry(s).card for i, s in enumerate(ids)}
    template = prompt(goal.objective, options, False)
    versions = {p: version(p) for p in ("groq", "langchain-groq", "langchain-core", "langsmith", "langgraph")}
    p = Permit(
        experiment=budget.experiment,
        freeze=budget.freeze,
        slot=slot,
        catalog=catalog.pin,
        request=public_pin(catalog, goal),
        budget=budget.pin,
        instructions=digest(SYSTEM),
        projection=digest([template, prompt(goal.objective, options, True)]),
        adapter=digest(versions),
        mode="live" if live else "controlled",
    )
    return p, template


class ControlledTransport(Protocol):
    async def __call__(self, message: str) -> Reply: ...


class _Accounted:
    """One graph invocation. Never reconstruct this object from a pending reservation."""

    def __init__(
        self,
        path: Path,
        catalog: Catalog,
        goal: Goal,
        book: Ledger,
        permit: Permit,
        confirm: Callable[[], str],
        send: ControlledTransport,
        deadline: float,
    ):
        self.path, self.catalog, self.goal = path, catalog, goal
        self.book, self.permit, self.confirm, self.send = book, permit, confirm, send
        self.deadline = deadline
        self.n = 0
        self.used: set[str] = set()

    def check(self) -> None:
        p = self.permit
        current(self.path, self.catalog, p.catalog)
        ensure(
            p == review(self.catalog, self.goal, self.book.budget, p.slot)[0] and self.confirm() == p.pin,
            "changed_approval",
        )
        if time.perf_counter() >= self.deadline:
            raise TimeoutError

    async def ask(self, message: str) -> Reply:
        self.check()
        p = self.permit
        ids = candidates(self.catalog, self.goal)
        keys = [x["id"] for x in json.loads(message)["alternatives"]]
        ensure(
            len(set(keys)) == len(ids) == len(keys)
            and not self.used.intersection(keys)
            and all(re.fullmatch("c[a-f0-9]{16}", x) for x in keys),
            "alias_mismatch",
        )
        expected = {k: self.catalog.entry(i).card for k, i in zip(keys, ids, strict=True)}
        ensure(message == prompt(self.goal.objective or "", expected, self.n > 0), "projection_changed")
        self.used.update(keys)
        if not self.n:
            self.book.reserve(p.slot, p.pin)
        self.n += 1
        self.check()
        self.book.intent(p.slot, p.pin, self.n)
        self.check()
        reply = await self.send(message)
        if not reply.tokens or reply.tokens < 0:
            self.book.acknowledge(p.slot, self.n, None)
            raise Refused("missing_usage", "stop and reconcile")
        repair = False
        try:
            parse(reply.content)
        except (ValueError, RecursionError):
            repair = self.n < self.book.budget.per_row
        self.book.acknowledge(p.slot, self.n, reply.tokens, repair=repair)
        self.check()
        return reply


async def controlled(
    path: Path,
    catalog: Catalog,
    goal: Goal,
    book: Ledger,
    permit: Permit,
    confirm: Callable[[], str],
    send: ControlledTransport,
) -> Plan:
    """Offline test harness for trusted doubles only. No engine or operator handle."""
    end = time.perf_counter() + book.budget.seconds
    adapter = _Accounted(path, catalog, goal, book, permit, confirm, send, end)
    with tracing_context(enabled=False):
        async with asyncio.timeout(book.budget.seconds):
            adapter.check()
            return await preview(
                path,
                catalog,
                goal,
                review=permit.catalog,
                advisor=adapter,
                limits=Limits(seconds=book.budget.seconds, calls=book.budget.per_row),
            )


def request_live(permit: Permit, *, owner_digest: str) -> NoReturn:
    """Review gate, deliberately no transport. A local flag cannot attest a billing ceiling."""
    ensure(permit.mode == "live" and permit.pin == owner_digest, "owner_review_required")
    raise Refused("live_disabled", "no verified spend enforcement, usage contract or isolated Groq process")
