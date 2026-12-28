"""Operator-only continuation. A local reservation can veto, never grant, an execution."""

from __future__ import annotations

import asyncio
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Literal, TypedDict
from uuid import UUID

from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context

from ..engine.errors import Refused
from ..engine.hosted import Generation
from ..engine.permissions import Grant
from ..engine.report import reference
from ..engine.service import Service
from ..engine.spec import HostedBoundary, Identifier
from .contracts import Catalog, Event, Goal, Plan, Proposal, Strict, bind, current, ensure, public_pin
from .graph import candidates, rank


class Outcome(Strict):
    run: UUID
    historical: Identifier
    reason: Identifier
    dispatch: Identifier
    writes: int | None
    uncertain: bool
    original: Identifier | None
    recovery: Identifier | None
    verified: tuple[str, ...]
    discrepancies: tuple[str, ...]
    missing: tuple[str, ...]
    hypotheses: tuple[()] = ()
    events: tuple[Event, ...]


def explain(doc: dict[str, Any], events: tuple[Event, ...] = ()) -> Outcome:
    """Keep only in-report evidence references. Unknown provenance is a gap."""
    known = {
        (e["ref"], e["evidence_id"])
        for e in doc["evidence"]
        if re.fullmatch(r"ev_[a-f0-9]{16}", e.get("evidence_id") or "")
    }
    verified = []
    gaps = []
    failed = []
    for item in doc["assertions"]:
        name = reference(item["id"])
        link = item.get("evidence_id")
        if (item["evidence"], link) not in known or item["result"] not in ("passed", "failed"):
            gaps.append(name)
        elif item["result"] == "failed":
            failed.append(f"{name} failed against {link}")
        else:
            verified.append(f"{name} passed against {link}")
    if not doc["assertions"]:
        gaps.append("no_assertions")
    if doc["write_uncertain"]:
        gaps.append("write_unconfirmed")
    original = doc.get("original_verification") or {}
    return Outcome(
        run=UUID(doc["run_id"]),
        historical=doc["historical_verdict"],
        reason=doc["reason_code"],
        dispatch=doc["dispatch_outcome"],
        writes=doc["writes_dispatched"],
        uncertain=doc["write_uncertain"],
        original=original.get("verdict"),
        recovery=doc["recovery"],
        verified=tuple(verified),
        discrepancies=tuple(failed),
        missing=tuple(gaps),
        events=events,
    )


class Stage(TypedDict):
    phase: str


class Desk:
    """Single local operator, private state directory, same trusted inputs on resume."""

    def __init__(self, service: Service):
        service.store.require_live()
        self.service = service
        self.file = service.store.directory / "planning.sqlite"
        ensure(not self.file.is_symlink(), "unsafe_state")
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS decisions (request TEXT PRIMARY KEY,"
                "pin TEXT UNIQUE NOT NULL, status TEXT NOT NULL, operation TEXT UNIQUE,"
                "trace TEXT NOT NULL, outcome TEXT)"
            )

    def connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.file, timeout=0.25)

    def register(self, path: Path, catalog: Catalog, goal: Goal, plan: Plan, *, review: str) -> str:
        current(path, catalog, review)
        p = plan.proposal
        if plan.status != "review" or not p:
            raise Refused("no_proposal", "review required")
        ids = candidates(catalog, goal)
        ensure(
            plan.request == public_pin(catalog, goal)
            and plan.catalog == review
            and plan.alternatives[:1] == (p.scenario,)
            and set(plan.alternatives) <= set(ids)
            and p == bind(catalog, goal, p.scenario),
            "invalid_proposal",
        )
        if goal.prefer:
            order = rank(catalog, goal, ids)
            ensure(not order or order[0] == p.scenario, "priority_mismatch")
        with closing(self.connect()) as db, db:
            result = db.execute(
                "INSERT OR IGNORE INTO decisions VALUES (?,?,'review',NULL,?,NULL)",
                (
                    plan.request,
                    p.pin,
                    plan.model_dump_json(
                        include={"source", "calls", "cost", "tokens", "elapsed_ms", "limits", "events"}
                    ),
                ),
            )
            ensure(result.rowcount == 1, "review_exists")
        return p.pin

    def reject(self, pin: str) -> None:
        with closing(self.connect()) as db, db:
            ensure(
                db.execute(
                    "UPDATE decisions SET status='rejected' WHERE pin=? AND status IN ('review','approved')",
                    (pin,),
                ).rowcount
                == 1,
                "decision_closed",
            )

    def _check(
        self,
        path: Path,
        catalog: Catalog,
        goal: Goal,
        p: Proposal,
        pin: str,
        gid: str,
        owner: Generation | None,
    ) -> str:
        self.service.store.require_live()
        t = current(path, catalog, p.catalog)
        ensure(
            p.pin == pin and p.scenario in candidates(catalog, goal) and p == bind(catalog, goal, p.scenario),
            "review_changed",
        )
        with self.service.store.transaction(reading=True) as db:
            row = db.execute(
                "SELECT operation_id,body FROM permissions WHERE id=? AND bound IS NULL AND spent IS NULL",
                (gid,),
            ).fetchone()
        if not row:
            raise Refused("permission_unavailable", "inspect the original journal")
        grant = Grant.model_validate_json(row[1])
        ensure((grant.grant_id, grant.operation_id) == (gid, row[0]), "permission_changed")
        sc = t.scenario(p.scenario)
        grant.check_time()
        grant.validate_binding(t, sc, self.service.environ)
        if isinstance(t.profile.write_boundary, HostedBoundary):
            if type(owner) is not Generation or self.service.browser is not None:
                raise Refused("operator_required", "renew review with a live owner")
            owner.check(t, sc, self.service.environ, self.service.store, gid)
        else:
            ensure(owner is None, "wrong_authority")
        return grant.operation_id

    def approve(
        self,
        path: Path,
        catalog: Catalog,
        goal: Goal,
        p: Proposal,
        *,
        confirmed: str,
        grant_id: str,
        owner: Generation | None = None,
    ) -> None:
        operation = self._check(path, catalog, goal, p, confirmed, grant_id, owner)
        with closing(self.connect()) as db, db:
            changed = db.execute(
                "UPDATE OR IGNORE decisions SET status='approved', operation=? "
                "WHERE request=? AND pin=? AND status='review'",
                (operation, public_pin(catalog, goal), confirmed),
            )
            ensure(changed.rowcount == 1, "decision_closed")

    def _record(self, pin: str, result: Outcome) -> None:
        with closing(self.connect()) as db, db:
            db.execute(
                "UPDATE decisions SET outcome=? WHERE pin=? AND status='started'",
                (result.model_dump_json(), pin),
            )

    def observe(self, pin: str) -> Outcome:
        """Reconcile the original only. A reservation without a bound run remains closed."""
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT operation,outcome FROM decisions WHERE pin=? AND status='started'", (pin,)
            ).fetchone()
        if not row:
            raise Refused("no_start", "no original to observe")
        with self.service.store.transaction(reading=True) as db:
            run = db.execute("SELECT bound FROM permissions WHERE operation_id=?", (row[0],)).fetchone()
        if not run or not run[0]:
            raise Refused("unbound_start", "manual inspection required")
        events = Outcome.model_validate_json(row[1]).events if row[1] else ()
        result = explain(self.service.reconcile_business(run[0]), events)
        self._record(pin, result)
        return result

    async def execute(
        self,
        path: Path,
        catalog: Catalog,
        goal: Goal,
        p: Proposal,
        *,
        confirmed: str,
        grant_id: str,
        owner: Generation | None = None,
    ) -> Outcome:
        events: list[Event] = []
        document: dict[str, Any] = {}
        result: Outcome | None = None

        def event(phase: Literal["journal", "execute", "assess", "report"], start: float) -> Stage:
            events.append(Event(phase=phase, code="complete", ms=(time.perf_counter() - start) * 1000))
            return Stage(phase=phase)

        async def journal(state: Stage) -> Stage:
            start = time.perf_counter()
            op = self._check(path, catalog, goal, p, confirmed, grant_id, owner)
            with closing(self.connect()) as db, db:
                changed = db.execute(
                    "UPDATE decisions SET status='started' WHERE request=? AND pin=? "
                    "AND operation=? AND status='approved'",
                    (public_pin(catalog, goal), confirmed, op),
                )
                ensure(changed.rowcount == 1, "decision_closed")
            return event("journal", start)

        async def execute_once(state: Stage) -> Stage:
            nonlocal document
            start = time.perf_counter()
            document = await self.service.verify(path, p.scenario, grant_id=grant_id, generation=owner)
            return event("execute", start)

        def assess(state: Stage) -> Stage:
            nonlocal result
            start = time.perf_counter()
            result = explain(document)
            document.clear()
            return event("assess", start)

        def report(state: Stage) -> Stage:
            nonlocal result
            start = time.perf_counter()
            assert result
            stage = event("report", start)
            result = result.model_copy(update={"events": tuple(events)})
            self._record(confirmed, result)
            return stage

        graph = StateGraph(Stage)
        graph.add_node("journal", journal)
        graph.add_node("execute", execute_once)
        graph.add_node("assess", assess)
        graph.add_node("report", report)
        graph.add_edge(START, "journal")
        graph.add_edge("journal", "execute")
        graph.add_edge("execute", "assess")
        graph.add_edge("assess", "report")
        graph.add_edge("report", END)
        with tracing_context(enabled=False):
            async with asyncio.timeout(125):
                await graph.compile().ainvoke(Stage(phase="approved"), {"recursion_limit": 6})
        assert result
        return result
