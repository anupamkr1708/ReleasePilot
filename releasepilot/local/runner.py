"""Runs one pass over a roster: offline arms first, then one owned server for the unresolved rows."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..planning.contracts import Catalog, Goal, Limits, Plan
from ..planning.graph import preview
from .config import Config
from .journal import Journal
from .resources import Sampler
from .runtime import LocalError, Server
from .selection import FirstPosition, Forbidden, Protocol, RecordingAdvisor, order_plan


@dataclass(frozen=True)
class Row:
    key: str
    group: str
    path: Path
    catalog: Catalog
    goal: Goal


@dataclass(frozen=True)
class Prepared:
    row: Row
    exact: Plan
    base: Plan

    @property
    def eligible(self) -> bool:
        return self.base.reason == "intent_unresolved" and len(self.base.alternatives) > 1


def summary(plan: Plan) -> dict[str, Any]:
    return {
        "status": plan.status,
        "reason": plan.reason,
        "scenario": plan.proposal.scenario if plan.proposal else None,
        "alternatives": list(plan.alternatives),
        "calls": plan.calls,
        "request": plan.request,  # identity of the catalog and goal
    }


def descriptions(row: Row, scenarios: Sequence[str]) -> list[str]:
    return [row.catalog.entry(s).card.description for s in scenarios]


async def prepare(rows: Sequence[Row], protocol: Protocol, limits: Limits) -> list[Prepared]:
    """Deterministic arms. Fails before any server start if the roster is not the declared one."""
    prepared = []
    for row in rows:
        common: dict[str, Any] = {"review": row.catalog.pin, "limits": limits}
        exact = await preview(row.path, row.catalog, row.goal, arm="exact", **common)
        base = await preview(row.path, row.catalog, row.goal, **common)
        prepared.append(Prepared(row, exact, base))
    eligible = sum(p.eligible for p in prepared)
    if (eligible, len(prepared) - eligible) != (protocol.eligible_rows, protocol.control_rows):
        raise LocalError("roster_mismatch", f"{eligible} eligible of {len(prepared)}")
    if protocol.max_attempts < eligible * protocol.attempts_per_row:
        raise LocalError("budget_mismatch")
    return prepared


class Budget:
    def __init__(self, protocol: Protocol):
        self.protocol, self.attempts, self.output = protocol, 0, 0

    def spend(self, max_tokens: int) -> None:
        if (
            self.attempts >= self.protocol.max_attempts
            or self.output + max_tokens > self.protocol.max_requested_output_tokens
        ):
            raise LocalError("budget_exhausted")
        self.attempts += 1
        self.output += max_tokens


def start_server(server: Server, journal: Journal, protocol: Protocol, sampler: Sampler) -> None:
    """Cold start plus one neutral warm-up token, both outside every row's deadline."""
    load_ms = server.start()
    sampler.pid = server.pid
    began = time.monotonic()
    server.complete(
        "Reply with one word.",
        "ready",
        'root ::= "ok"',
        max_tokens=protocol.warmup_tokens,
        deadline=began + 60,
    )
    journal.append("server", load_ms=load_ms, warmup_ms=(time.monotonic() - began) * 1000)


async def run_pass(
    rows: Sequence[Row],
    *,
    config: Config,
    protocol: Protocol,
    reverse: bool,
    server: Server,
    journal: Journal,
    sampler: Sampler,
    header: dict[str, Any],
) -> str:
    """Returns the final status. Every exit path writes an end record and stops the server."""
    direction = "reverse" if reverse else "forward"
    seconds = config.limits.request_seconds
    limits = Limits(seconds=seconds, calls=protocol.attempts_per_row)
    budget = Budget(protocol)
    status, shutdown = "interrupted", None
    journal.append("run", direction=direction, **header)
    try:
        prepared = await prepare(rows, protocol, limits)
        flipped = order_plan({p.row.key: p.row.goal.target for p in prepared if p.eligible}, protocol.seed)
        shown = {key: value != reverse for key, value in flipped.items()}
        journal.append(
            "roster",
            rows=[
                {"key": p.row.key, "group": p.row.group, "target": p.row.goal.target, "eligible": p.eligible}
                for p in prepared
            ],
        )
        for p in prepared:
            journal.append("row", arm="A", key=p.row.key, **summary(p.exact))
            journal.append("row", arm="B", key=p.row.key, **summary(p.base))
            common: dict[str, Any] = {"review": p.row.catalog.pin, "limits": limits}
            if p.eligible:
                first = FirstPosition(reverse=shown[p.row.key])
                plan = await preview(p.row.path, p.row.catalog, p.row.goal, advisor=first, **common)
                journal.append("row", arm="P", key=p.row.key, **summary(plan))
            else:
                forbidden = Forbidden()
                plan = await preview(p.row.path, p.row.catalog, p.row.goal, advisor=forbidden, **common)
                journal.append("row", arm="P", key=p.row.key, **summary(plan))
                journal.append(
                    "row", arm="C", key=p.row.key, model_calls=forbidden.calls, wall_ms=None, **summary(plan)
                )

        start_server(server, journal, protocol, sampler)
        restarts, broken = 0, False
        for p in (p for p in prepared if p.eligible):
            if sampler.low.is_set():
                status = "aborted_low_memory"
                break
            if broken:
                restarts += 1
                if restarts > protocol.max_server_restarts:
                    status = "aborted_restarts"
                    break
                journal.append("restart", before=p.row.key, **server.stop())
                start_server(server, journal, protocol, sampler)
            began = time.monotonic()
            advisor = RecordingAdvisor(
                server.complete,
                journal,
                key=p.row.key,
                direction=direction,
                seed=protocol.seed,
                scenarios=p.base.alternatives,
                descriptions=descriptions(p.row, p.base.alternatives),
                reverse=shown[p.row.key],
                deadline=began + seconds,
                max_tokens=config.limits.max_tokens,
                spend=budget.spend,
            )
            plan = await preview(
                p.row.path,
                p.row.catalog,
                p.row.goal,
                review=p.row.catalog.pin,
                advisor=advisor,
                limits=limits,
            )
            wall = (time.monotonic() - began) * 1000
            journal.append(
                "row",
                arm="C",
                key=p.row.key,
                model_calls=advisor.attempts,
                wall_ms=wall,
                deadline_miss=plan.reason == "deadline" or wall > seconds * 1000,
                **summary(plan),
            )
            broken = advisor.broken
            if advisor.fault:
                status = f"aborted_{advisor.fault}"
                break
        else:
            status = "complete"
    except LocalError as exc:
        status = f"aborted_{exc.code}"
    except TimeoutError:
        status = "aborted_timeout"
    except asyncio.CancelledError:
        raise
    finally:
        shutdown = server.stop()
        sampler.sample()
        journal.append(
            "end",
            status=status,
            attempts=budget.attempts,
            requested_output_tokens=budget.output,
            resources=sampler.usage.report(),
            shutdown=shutdown,
        )
    return status
