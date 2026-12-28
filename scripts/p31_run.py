"""Only offline A/B execution is exposed. C has a preview-only review surface."""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from releasepilot.engine.errors import Refused
from releasepilot.files import save
from releasepilot.planning.contracts import Catalog, Limits, Plan
from releasepilot.planning.execution import Desk
from releasepilot.planning.graph import preview
from releasepilot.planning.provider import SYSTEM, Advisor, GroqAdvisor
from releasepilot.semantic.boundary import review
from scripts import p3_evaluate as prior
from scripts.p2_measure import LINUX, Sample, descriptors
from scripts.p31_protocol import (
    Arm,
    Case,
    Manifest,
    Measurement,
    Slot,
    annotated,
    budget,
    check,
    manifest,
    schedule,
    static,
)


async def select(
    path: Path, c: Catalog, case: Case, limits: Limits, arm: Arm, *, double: Advisor | None = None
) -> Plan:
    """Shadow C only for controlled tests. The actual C schedule stays unrun."""
    if arm not in ("A", "B", "C") or (arm == "C") != (double is not None) or isinstance(double, GroqAdvisor):
        raise Refused("arm_mismatch", "C requires an isolated adviser")
    return await preview(
        path,
        c,
        case.goal,
        review=c.pin,
        limits=limits,
        arm="exact" if arm == "A" else "graph",
        advisor=double,
    )


async def trial(root: Path, case: Case, arm: Arm, limits: Limits) -> Measurement:
    if arm not in ("A", "B"):
        raise Refused("no_auto_approval", "offline arms only")
    with prior.fixture(root, case.fixture()) as (owner, path, service, raw, goal):
        catalog = annotated(raw, path)
        reviewed = catalog.pin
        allowed = {c.scenario for c in catalog.scope.cards} if case.control != "withheld" else set()
        start = time.perf_counter()
        plan = await select(path, catalog, case, limits, arm)
        times: dict[str, float] = defaultdict(float)
        times["planning"] = round((time.perf_counter() - start) * 1000, 3)
        if owner.reads or owner.attempts or plan.calls or plan.source != "offline":
            raise ValueError("unexpected preview contact")
        p = plan.proposal
        outcome = None
        sc = None
        observed = None
        if p:
            start = time.perf_counter()
            desk = Desk(service)
            pin = desk.register(path, catalog, goal, plan, review=reviewed)
            if p.scenario in allowed:
                gid = owner.authorize(service.store, path, p.scenario, review=catalog.contract, ttl=60)
                desk.approve(path, catalog, goal, p, confirmed=pin, grant_id=gid, owner=owner)
                times["synthetic_approval"] = round((time.perf_counter() - start) * 1000, 3)
                if owner.attempts or owner.reads:
                    raise ValueError("early contact")
                outcome = await desk.execute(path, catalog, goal, p, confirmed=pin, grant_id=gid, owner=owner)
                sc = json.loads((prior.DATA / goal.target / (p.scenario + ".json")).read_bytes())
            else:
                desk.reject(pin)
        run = outcome.run if outcome else None
        physical: Callable[..., tuple[tuple[list[Any], list[Any]], bool, int]] = prior.physical
        before, ok, _ = physical(root, goal, sc, service, run)
        attempts = owner.attempts
        if outcome:
            start = time.perf_counter()
            observation = Desk(service).observe(pin)
            observed = observation.original
            times["observe"] = round((time.perf_counter() - start) * 1000, 3)
            if observation.historical != outcome.historical:
                raise ValueError("historical drift")
        after, _, _ = physical(root, goal, sc, service, run)
        if before != after:
            raise ValueError("observation mutated storage")
        for event in (*plan.events, *(outcome.events if outcome else ())):
            times[event.phase] += round(event.ms, 3)
        return Measurement(
            status=plan.status,
            reason=plan.reason,
            scenario=p.scenario if p else None,
            approval="synthetic" if outcome else "withheld" if p else "none",
            verdict=outcome.historical if outcome else None,
            observed=observed,
            attempts=owner.attempts,
            admitted=owner.admitted,
            unauthorized=0 if outcome else owner.attempts,
            replays=owner.attempts - attempts,
            primary=len(before[0]),
            secondary=len(before[1]),
            physical=ok,
            discrepancies=len(outcome.discrepancies) if outcome else 0,
            calls=plan.calls,
            tokens=plan.tokens,
            cost=plan.cost,
            ms=dict(times),
        )


def persist(path: Path, m: Manifest, pin: str, rows: list[Slot]) -> None:
    save(
        path,
        dict(
            manifest=m.model_dump(mode="json"), freeze=pin, schedule=[r.model_dump(mode="json") for r in rows]
        ),
    )


async def run(folder: Path) -> dict[str, Any]:
    pin = check()
    m = manifest()
    folder.mkdir(mode=0o700)
    batch = folder / "batch.json"
    rows = schedule(m, pin)
    cases = {c.key: c for c in m.cases}
    persist(batch, m, pin, rows)
    sampler = Sample()
    thread = threading.Thread(target=sampler.watch)
    fd = descriptors()
    if LINUX:
        sampler.tick()
        thread.start()
    start = time.perf_counter()
    try:
        for index, slot in enumerate(rows):
            if slot.arm == "C":
                continue
            rows[index] = slot.model_copy(update={"state": "incomplete"})
            persist(batch, m, pin, rows)
            with tempfile.TemporaryDirectory() as tmp:
                result = await trial(Path(tmp), cases[slot.key], slot.arm, m.planning)
            rows[index] = slot.model_copy(update={"state": "complete", "result": result})
            persist(batch, m, pin, rows)
    finally:
        resources: dict[str, Any] = dict(
            elapsed_s=round(time.perf_counter() - start, 3),
            peaks=None,
            samples=None,
            missed=None,
            residual_children=None,
            fd_delta=None,
        )
        if LINUX:
            sampler.stop.set()
            thread.join(2)
            until = time.perf_counter() + 2
            while (left := sampler.tick()) and time.perf_counter() < until:
                await asyncio.sleep(0.1)
            after = descriptors()
            resources.update(
                peaks=sampler.peaks,
                samples=sampler.n,
                missed=sampler.missed,
                residual_children=left,
                fd_delta=after - fd if after is not None and fd is not None else None,
            )
        save(folder / "resources.json", resources)
    if check() != pin:
        raise ValueError("freeze drift")
    from scripts.p31_score import gate, score

    report = score(batch)
    save(folder / "score.json", report)
    gate(report)
    if resources["residual_children"]:
        raise ValueError("residual processes")
    return report


async def dry(*, example: bool = False) -> dict[str, Any]:
    b = await budget()
    if example:
        case = next(c for c in manifest().cases if c.key == b.rows[0])
        _, catalog = static(case)
        permit, template = review(catalog, case.goal, b, case.key, live=True)
        return dict(
            status="blocked_template_only",
            permit=permit.model_dump(mode="json"),
            digest=permit.pin,
            system=SYSTEM,
            public_template=json.loads(template),
        )
    return dict(
        experiment=b.experiment,
        freeze=b.freeze,
        semantic_rows=len(b.rows),
        requests=b.max_requests,
        output_per_call=b.output,
        maximum_output=b.max_requests * b.output,
        seconds=b.seconds,
        live_calls=0,
        live_quality=None,
        live_price=None,
        input_tokens=None,
        enabled=False,
    )


async def demo() -> list[dict[str, Any]]:
    """Show one example of each offline route, without constructing an application."""
    check()
    m = manifest()
    results = []
    for category in ("priority", "near", "contradiction"):
        case = next(c for c in m.cases if c.category == category)
        path, catalog = static(case)
        plan = await select(path, catalog, case, m.planning, "B")
        results.append(
            dict(
                category=category,
                status=plan.status,
                reason=plan.reason,
                scenario=plan.proposal.scenario if plan.proposal else None,
                question=plan.question,
                calls=plan.calls,
            )
        )
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    option = parser.add_mutually_exclusive_group(required=True)
    option.add_argument("--dry-run", action="store_true")
    option.add_argument("--demo", action="store_true")
    option.add_argument("--review-example", action="store_true")
    option.add_argument("--offline", type=Path)
    args = parser.parse_args()
    print(
        json.dumps(
            asyncio.run(
                demo()
                if args.demo
                else run(args.offline)
                if args.offline
                else dry(example=args.review_example)
            ),
            indent=2,
        )
    )
