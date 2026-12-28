"""Bounded preview graph. Only validated choices and fixed event codes enter state."""

from __future__ import annotations

import asyncio
import secrets
import time
from pathlib import Path
from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context

from ..engine.errors import EngineError
from ..engine.evidence import decode
from ..engine.permissions import digest
from .contracts import Card, Catalog, Event, Goal, Limits, Plan, Selection, bind, current, ensure, public_pin
from .provider import Advisor, GroqAdvisor, prompt


class State(TypedDict):
    route: str
    ids: tuple[str, ...]
    code: str


def candidates(c: Catalog, g: Goal) -> tuple[str, ...]:
    ensure(
        (c.scope.target, c.scope.operation, c.scope.effect) == (g.target, g.operation, g.effect),
        "out_of_scope",
    )
    ensure(len({f.name for f in g.facts}) == len(g.facts), "contradictory_facts")
    schema = c.scope.cards[0].values()
    ensure(
        all(f.name in schema and type(schema[f.name]) is type(f.value) for f in g.facts), "unsupported_fact"
    )
    ensure(all(type(schema.get(p.name)) is int for p in g.prefer), "unsupported_priority")
    ids = tuple(
        sorted(
            card.scenario
            for card in c.scope.cards
            if (g.scenario is None or g.scenario == card.scenario)
            and all(card.values()[f.name] == f.value for f in g.facts)
        )
    )
    ensure(bool(ids), "no_candidate")
    return ids


def rank(c: Catalog, g: Goal, ids: tuple[str, ...]) -> tuple[str, ...]:
    """Lexicographic optimization with exact typed attributes. No semantic string heuristics."""

    def key(sid: str) -> tuple[int, ...]:
        attrs = c.entry(sid).card.values()
        return tuple(int(attrs[p.name]) * (1 if p.direction == "min" else -1) for p in g.prefer)

    ordered = tuple(sorted(ids, key=key))
    return ordered if len(ids) == 1 or key(ordered[0]) != key(ordered[1]) else ()


def parse(text: str) -> Selection:
    if len(text) > 1024:
        raise ValueError("oversize")
    raw = decode(text.encode("utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("ranking"), list):
        raise ValueError("invalid")
    return Selection.model_validate({**raw, "ranking": tuple(raw["ranking"])})


DEFAULT_LIMITS = Limits()


async def preview(
    path: Path,
    catalog: Catalog,
    goal: Goal,
    *,
    review: str,
    advisor: Advisor | None = None,
    limits: Limits = DEFAULT_LIMITS,
    arm: Literal["graph", "exact"] = "graph",
    answer: tuple[Plan, str] | None = None,
) -> Plan:
    """Preview local files only. A clarification answer is a single explicit operator choice."""
    events: list[Event] = []
    calls = 0
    tokens: int | None = 0
    reply = ""
    aliases: dict[str, Card] = {}
    request = public_pin(catalog, goal)
    live = isinstance(advisor, GroqAdvisor)
    previous = answer[0] if answer else None
    if previous:
        ensure(
            previous.request == request
            and previous.catalog == review
            and previous.status == "clarify"
            and not previous.clarified
            and previous.limits == limits,
            "invalid_clarification",
        )
        events.extend(previous.events)
        calls, tokens = previous.calls, previous.tokens
    started = time.perf_counter()
    prior_ms = previous.elapsed_ms if previous else 0.0
    end = started + limits.seconds - prior_ms / 1000
    source: Literal["offline", "controlled", "groq"] = (
        previous.source if previous else "groq" if live else "controlled" if advisor else "offline"
    )

    def guard() -> float:
        ensure(len(events) < limits.transitions, "transition_limit")
        now = time.perf_counter()
        if now >= end:
            raise TimeoutError
        return now

    def finish(phase: Any, began: float, route: str, ids: tuple[str, ...], code: str) -> State:
        events.append(Event(phase=phase, code=code, ms=round(1000 * (time.perf_counter() - began), 3)))
        return State(route=route, ids=ids, code=code)

    def intake(state: State) -> State:
        t = guard()
        current(path, catalog, review)
        return finish("intake", t, "eligible", (), "reviewed")

    def eligible(state: State) -> State:
        t = guard()
        ids = candidates(catalog, goal)
        if answer:
            chosen = answer[1]
            ensure(chosen in ids and chosen in answer[0].alternatives, "invalid_answer")
            return finish("eligible", t, "review", (chosen,), "operator_choice")
        if goal.objective:
            exact = tuple(i for i in ids if catalog.entry(i).card.description == goal.objective)
            if len(exact) == 1:
                return finish("eligible", t, "review", exact, "exact_description")
            if arm == "graph" and advisor and len(ids) > 1:
                return finish("eligible", t, "ask", ids, "semantic_choice")
            return finish("eligible", t, "clarify", ids, "intent_unresolved")
        if goal.scenario or (goal.facts and len(ids) == 1):
            return finish("eligible", t, "review", ids, "exact_facts")
        if goal.prefer and arm == "graph":
            return finish("eligible", t, "rank", ids, "typed_priority")
        return finish("eligible", t, "clarify", ids, "choice_required")

    def optimize(state: State) -> State:
        t = guard()
        ordered = rank(catalog, goal, state["ids"])
        return finish(
            "rank",
            t,
            "review" if ordered else "clarify",
            ordered or state["ids"],
            "unique_optimum" if ordered else "tied_priorities",
        )

    async def ask(state: State) -> State:
        nonlocal calls, reply, tokens, aliases
        t = guard()
        assert advisor and goal.objective
        ensure(calls < limits.calls, "call_limit")
        if isinstance(advisor, GroqAdvisor):
            ensure(advisor.pin == request, "egress_denied")
            ensure(advisor.remaining > 0, "call_limit")
        nonce = secrets.token_hex(16)
        aliases = {"c" + digest([nonce, request, i])[:16]: catalog.entry(i).card for i in state["ids"]}
        message = prompt(goal.objective, aliases, calls > 0)
        calls += 1
        try:
            response = await advisor.ask(message)
            tokens = None if tokens is None or response.tokens is None else tokens + response.tokens
            reply = response.content
        except TimeoutError:
            tokens = None
            raise
        except Exception:
            tokens = None
            return finish("ask", t, "stop", (), "provider_unavailable")
        return finish("ask", t, "validate", state["ids"], "reply_received")

    def validate(state: State) -> State:
        nonlocal reply
        t = guard()
        try:
            pick = parse(reply)
        except (ValueError, RecursionError):
            retry = calls < limits.calls
            return finish(
                "validate", t, "ask" if retry else "stop", state["ids"] if retry else (), "invalid_reply"
            )
        finally:
            reply = ""
        if any(key not in aliases for key in pick.ranking):
            return finish("validate", t, "stop", (), "unknown_choice")
        if pick.decision == "propose":
            ids = tuple(aliases[key].scenario for key in pick.ranking)
            return finish("validate", t, "review", ids, "semantic_proposal")
        if pick.decision == "clarify":
            return finish("validate", t, "clarify", state["ids"], "intent_unresolved")
        return finish("validate", t, "stop", (), "advisor_abstained")

    def terminal(state: State) -> State:
        t = guard()
        current(path, catalog, review)
        return finish(state["route"], t, state["route"], state["ids"], state["code"])

    def route(state: State) -> str:
        return state["route"]

    graph = StateGraph(State)
    graph.add_node("intake", intake)
    graph.add_node("eligible", eligible)
    graph.add_node("rank", optimize)
    graph.add_node("ask", ask)
    graph.add_node("validate", validate)
    graph.add_edge(START, "intake")
    graph.add_edge("intake", "eligible")
    for name in ("eligible", "rank", "ask", "validate"):
        graph.add_conditional_edges(name, route)
    for name in ("clarify", "review", "stop"):
        graph.add_node(name, terminal)
        graph.add_edge(name, END)
    ids: tuple[str, ...] = ()
    status: Literal["review", "clarify", "abstain"] = "abstain"
    try:
        with tracing_context(enabled=False):
            async with asyncio.timeout(max(0, end - time.perf_counter())):
                state = await graph.compile().ainvoke(
                    State(route="intake", ids=(), code="start"), {"recursion_limit": 14}
                )
                if time.perf_counter() >= end:
                    raise TimeoutError
        code = state["code"]
        ids = state["ids"]
        if state["route"] == "review":
            status = "review"
        if state["route"] == "clarify":
            status = "clarify"
    except TimeoutError:
        code = "deadline"
        if calls:
            tokens = None
    except EngineError as exc:
        code = exc.code
    if (
        status == "abstain"
        and len(events) < limits.transitions
        and (not events or events[-1].phase != "stop")
    ):
        events.append(
            Event(
                phase="stop",
                code=code,
                ms=max(0, prior_ms + (time.perf_counter() - started) * 1000 - sum(e.ms for e in events)),
            )
        )
    return Plan(
        status=status,
        reason=code,
        proposal=bind(catalog, goal, ids[0]) if status == "review" else None,
        alternatives=ids,
        question="Which reviewed option do you intend? "
        + " or ".join(f"{i} ({catalog.entry(i).card.description})" for i in ids)
        if status == "clarify"
        else None,
        events=tuple(events),
        elapsed_ms=prior_ms + (time.perf_counter() - started) * 1000,
        calls=calls,
        tokens=tokens,
        cost=None if source == "groq" and calls else 0.0,
        source=source,
        clarified=bool(answer),
        request=request,
        catalog=review,
        limits=limits,
    )
