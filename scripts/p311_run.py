"""Loopback only. No automatic resume, no live option."""

from __future__ import annotations

import argparse
import asyncio
import json
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from releasepilot.engine.permissions import digest
from releasepilot.experiment.scoring import Observation
from releasepilot.files import save
from releasepilot.planning.contracts import Plan, current, ensure
from releasepilot.planning.execution import Desk
from releasepilot.semantic.ledger import Ledger
from scripts import p3_evaluate as p3
from scripts.p2_measure import LINUX, Sample, descriptors
from scripts.p311_evidence import Proof, ingest, journal, physical, provision, record, storage
from scripts.p311_protocol import Case, Operator, Slot, budget, check, consent, plan_for, roster


async def trial(
    folder: Path,
    case: Case,
    s: Slot,
    book: Ledger,
    *,
    reviewer: Callable[[Plan], tuple[str, bool]] | None = None,
) -> tuple[Observation, Proof]:
    b = book.budget
    folder.mkdir(parents=True, mode=0o700)
    with p3.fixture(folder, case.fixture()) as (owner, path, service, c, goal):
        desk = Desk(service)
        policy = Operator(case, c)
        permit = consent(c, case, b) if s.arm == "C-controlled" and case.key in b.rows else None
        approved = permit.pin if permit else ""
        times: dict[str, float] = defaultdict(float)
        start = time.perf_counter()
        plan, attempts = await plan_for(path, c, case, s.arm, book, permit, lambda: approved)
        times["planning"] = (time.perf_counter() - start) * 1000
        ensure(
            not owner.reads
            and not owner.attempts
            and plan.calls == len(attempts)
            and plan.source == ("controlled" if permit else "offline"),
            "preview_contact",
        )
        if permit:
            ensure(
                bool(attempts) and attempts[-1].outcome == "valid" and not book.audit().get("blocked"),
                "advice_stopped",
            )
        p = plan.proposal
        decision = outcome = observed = key = None
        if p:
            start = time.perf_counter()
            confirmed = desk.register(path, c, goal, plan, review=c.pin)
            review_pin, accept = reviewer(plan) if reviewer else (confirmed, True)
            ensure(type(accept) is bool and review_pin == confirmed, "review_changed")
            decision = policy.decide(plan, confirmed=review_pin, accept=accept, synthetic=reviewer is None)
            if decision.action == "reject":
                desk.reject(confirmed)
            else:
                current(path, c, c.pin)
                ensure(
                    check() == b.freeze and (not permit or approved == consent(c, case, b).pin),
                    "changed_review",
                )
                gid = owner.authorize(service.store, path, p.scenario, review=c.contract, ttl=60)
                desk.approve(path, c, goal, p, confirmed=confirmed, grant_id=gid, owner=owner)
            times["synthetic_review" if reviewer is None else "operator_review"] = (
                time.perf_counter() - start
            ) * 1000
            ensure(not owner.reads and not owner.attempts, "early_contact")
            if decision.action == "accept":
                outcome = await desk.execute(path, c, goal, p, confirmed=confirmed, grant_id=gid, owner=owner)
                run = str(outcome.run)
                key = service.store.business(run)["grant"].key
                save(folder / "original.json", outcome.model_dump(mode="json"))
                before = storage(folder, case)
                original = service.store.run(run)["record"]
                count = owner.attempts
                start = time.perf_counter()
                observed = Desk(service).observe(confirmed)
                times["observe"] = (time.perf_counter() - start) * 1000
                ensure(
                    before == storage(folder, case)
                    and count == owner.attempts
                    and original == service.store.run(run)["record"]
                    and observed.historical == outcome.historical,
                    "observation_mutation",
                )
        for event in (*plan.events, *(outcome.events if outcome else ())):
            times[event.phase] += event.ms
        start = time.perf_counter()
        state = physical(folder, case, p.scenario if p else None, key, owner.projection)
        proof = Proof(
            catalog=c.pin,
            request=plan.request,
            permit=approved or None,
            decision=decision,
            original=outcome,
            observed=observed,
            projection=owner.projection,
            journal=journal(folder, case),
        )
        times["oracle"] = (time.perf_counter() - start) * 1000
        result = Observation.model_validate(
            dict(
                selected=p.scenario if p else None,
                reason=plan.reason,
                decision="approved" if outcome else "withheld" if decision else "none",
                verdict=outcome.historical if outcome else None,
                evidence=digest(outcome.model_dump(mode="json")) if outcome else None,
                observation=observed.original if observed else None,
                advice=attempts,
                dispatches=outcome.writes if outcome else 0,
                attempts=owner.attempts,
                admissions=owner.admitted,
                ms={k: round(v, 3) for k, v in times.items()},
                **state,
            )
        )
        return result, proof


async def execute(root: Path) -> None:
    from scripts.p311_score import gate, score

    start = time.perf_counter()
    book, batch = provision(root, await budget())
    cases = {r.key: r for r in roster().rows}
    baseline = descriptors()
    sample = Sample() if LINUX else None
    if sample:
        thread = threading.Thread(target=sample.watch, daemon=True)
        thread.start()
    try:
        for i, s in enumerate(batch.slots):
            if s.arm == "C-live":
                continue
            batch = record(book, batch, i, s.model_copy(update=dict(state="pending")))
            try:
                result, proof = await trial(root / s.arm / s.key, cases[s.key], s, book)
            except BaseException:
                record(book, batch, i, s.model_copy(update=dict(state="uncertain")))
                raise
            state = "withheld" if result.decision == "withheld" else "complete"
            batch = record(book, batch, i, s.model_copy(update=dict(state=state, result=result)), proof)
        report = score(await ingest(root, root / "batch.json"))
        save(root / "score.json", report)
        gate(report)
    finally:
        resources: dict[str, Any] = {"elapsed_s": time.perf_counter() - start, "linux": None}
        if sample:
            sample.stop.set()
            thread.join()
            until = time.perf_counter() + 2
            while (remaining := sample.tick()) and time.perf_counter() < until:
                time.sleep(0.05)
            resources["linux"] = dict(
                peaks=sample.peaks,
                samples=sample.n,
                missed=sample.missed,
                residual_children=remaining,
                initial_fds=baseline,
                final_fds=descriptors(),
            )
        save(root / "resources.json", resources)
    if sample:
        ensure(not remaining, "residual_process")


async def dry() -> dict[str, Any]:
    b = await budget()
    return dict(
        **b.model_dump(mode="json"),
        max_output_tokens=b.max_requests * b.output,
        input_tokens=None,
        actual_usage=None,
        price=None,
        live_requests=0,
        authorized=False,
    )


async def main() -> None:
    from scripts.p311_score import score

    parser = argparse.ArgumentParser()
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--dry-run", action="store_true")
    actions.add_argument("--controlled", type=Path)
    actions.add_argument("--inspect", nargs=2, type=Path, metavar=("AUTHORITY_ROOT", "SUBMISSION"))
    args = parser.parse_args()
    if args.dry_run:
        print(json.dumps(await dry(), indent=2))
    elif args.inspect:
        print(json.dumps(score(await ingest(args.inspect[0].resolve(), args.inspect[1])), indent=2))
    else:
        await execute(args.controlled.resolve())
        print("Local controlled trial verified. Live unrun.")


if __name__ == "__main__":
    asyncio.run(main())
