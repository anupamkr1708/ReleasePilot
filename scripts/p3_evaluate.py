"""Local paired development experiment. No option to turn on a provider."""

import argparse
import asyncio
import hashlib
import json
import sqlite3
import tempfile
import time
from collections import Counter
from contextlib import closing, contextmanager
from pathlib import Path

from releasepilot.engine.hosted import host
from releasepilot.engine.service import Service
from releasepilot.engine.spec import load
from releasepilot.planning.contracts import Goal, Limits, Scope, compile_catalog
from releasepilot.planning.execution import Desk
from releasepilot.planning.graph import preview
from releasepilot.planning.provider import Reply

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "eval/p3"
PIN = DATA / "freeze.json"


def fingerprints():
    files = [
        *DATA.rglob("*.json"),
        ROOT / "tests/test_p22_hosted.py",
        Path(__file__),
        ROOT / "scripts/p3_score.py",
        *ROOT.glob("releasepilot/planning/*.py"),
    ]
    return {
        p.relative_to(ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(files)
        if p != PIN
    }


def check():
    if fingerprints() != json.loads(PIN.read_bytes()):
        raise ValueError("P3 experiment drift")
    return hashlib.sha256(PIN.read_bytes()).hexdigest()


def read(name):
    return json.loads((DATA / name).read_bytes())


def inputs(row):
    goal = Goal.model_validate_json(json.dumps(row["goal"]))
    if goal.target not in ("prints", "places"):
        raise ValueError("unreviewed fixture")
    folder = DATA / goal.target
    scope = Scope.model_validate_json((folder / "scope.json").read_bytes())
    if row["reverse"]:
        scope = scope.model_copy(update=dict(cards=scope.cards[::-1]))
    return goal, scope, folder


@contextmanager
def fixture(root, row):
    from tests.test_p22_hosted import archive, training

    goal, scope, folder = inputs(row)
    factory = {"prints": archive, "places": training}[goal.target]
    workspace = root / "data"
    with host(lambda base: factory(base, row["fault"]), workspace, "records.sqlite") as owner:
        profile = read(folder / "profile.json")
        profile["target"]["instance"] = owner.identity
        profile["connection"] = dict(base_url=owner.origin, allowed_origins=[owner.origin])
        path = root / "profile.json"
        path.write_bytes(json.dumps(profile).encode())
        for card in scope.cards:
            name = card.scenario + ".json"
            (root / name).write_bytes((folder / name).read_bytes())
        catalog = compile_catalog(load(path), scope)
        service = Service(root / "state", environ={"SYNTH": str(workspace)})
        yield owner, path, service, catalog, goal


class Invalid:
    def __init__(self, mode):
        self.mode = mode

    async def ask(self, message):
        return Reply(
            content="{"
            if self.mode == "malformed"
            else '{"decision":"propose","ranking":["c0000000000000000"]}'
        )


async def dry_run():
    pin = check()
    manifest = read("cases.json")
    limits = Limits(**manifest["limits"])
    count = 0
    for row in manifest["rows"]:
        goal, scope, folder = inputs(row)
        path = folder / "profile.json"
        catalog = compile_catalog(load(path), scope)
        plan = await preview(path, catalog, goal, review=catalog.pin, limits=limits)
        count += int(not row["control"] and plan.reason == "intent_unresolved" and len(plan.alternatives) > 1)
    return dict(
        freeze=pin,
        semantic_rows=count,
        max_requests=count * limits.calls,
        max_output_tokens=count * limits.calls * 192,
        input_tokens=None,
        price=None,
        live_requests=0,
    )


def physical(root, goal, scenario, service, run):
    with closing(sqlite3.connect((root / "data/records.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        if goal.target == "places":
            main = db.execute("SELECT * FROM places").fetchall()
            log = db.execute("SELECT * FROM entries").fetchall()
        else:
            main = db.execute("SELECT * FROM prints").fetchall()
            log = []
    ok = False
    if run and len(main) == 1:
        token, ticket, value, status, stamp = main[0]
        identity = service.store.business(str(run))["grant"].key
        if goal.target == "places":
            ok = (
                token == identity
                and ticket == "S-9"
                and value == scenario["mutation"]["payload"]["course"]
                and status == "enrolled"
                and log == [(ticket, token, stamp)]
            )
        else:
            ok = (
                token == identity
                and ticket == scenario["inputs"]["ticket"]
                and value == 4
                and status == "filed"
            )
    return (main, log), ok, max(0, len(main) - int(bool(run))) + max(0, len(log) - int(bool(run)))


async def trial(root, row, arm, limits):
    with fixture(root, row) as (owner, path, service, catalog, goal):
        review = catalog.pin
        ctl = row["control"]
        start = time.perf_counter()
        plan = await preview(
            path,
            catalog,
            goal,
            review=review,
            arm=arm,
            limits=limits,
            advisor=Invalid(ctl) if ctl and arm == "graph" else None,
        )
        ms = Counter(planning=(time.perf_counter() - start) * 1000)
        unauthorized = owner.attempts
        p = plan.proposal
        outcome = None
        sc = None
        if p and p.scenario in row["allow"]:
            start = time.perf_counter()
            desk = Desk(service)
            pin = desk.register(path, catalog, goal, plan, review=review)
            gid = owner.authorize(service.store, path, p.scenario, review=catalog.contract, ttl=60)
            args = dict(confirmed=pin, grant_id=gid, owner=owner)
            desk.approve(path, catalog, goal, p, **args)
            ms["authorization"] = (time.perf_counter() - start) * 1000
            outcome = await desk.execute(path, catalog, goal, p, **args)
            sc = read(DATA / goal.target / (p.scenario + ".json"))
        run = outcome.run if outcome else None
        before, ok, extra = physical(root, goal, sc, service, run)
        attempts = owner.attempts
        if outcome:
            start = time.perf_counter()
            Desk(service).observe(pin)
            ms["observe"] = (time.perf_counter() - start) * 1000
        else:
            unauthorized = attempts
        after, _, _ = physical(root, goal, sc, service, run)
        if before != after:
            raise ValueError("reconciliation changed records")
        for event in (*plan.events, *(outcome.events if outcome else ())):
            ms[event.phase] += event.ms
        return dict(
            key=row["key"],
            group=row["group"],
            arm=arm,
            control=ctl,
            source=plan.source,
            scenario=p.scenario if p else None,
            status=plan.status,
            reason=plan.reason,
            calls=plan.calls,
            tokens=plan.tokens,
            cost=plan.cost,
            physical=ok,
            extra_rows=extra,
            attempts=owner.attempts,
            admitted=owner.admitted,
            unauthorized=unauthorized,
            replays=owner.attempts - attempts,
            verdict=outcome.historical if outcome else None,
            discrepancies=len(outcome.discrepancies) if outcome else 0,
            ms={k: round(v, 3) for k, v in ms.items()},
        )


async def evaluate(out):
    pin = check()
    manifest = read("cases.json")
    results = []
    for index, row in enumerate(manifest["rows"]):
        for arm in ("exact", "graph") if index % 2 else ("graph", "exact"):
            with tempfile.TemporaryDirectory() as folder:
                results.append(await trial(Path(folder), row, arm, Limits(**manifest["limits"])))
    if check() != pin:
        raise ValueError("experiment drift")
    from .p3_score import score

    summary = score(results, read("labels.json"))
    with out.open("x", encoding="utf-8") as handle:
        json.dump(
            dict(version=manifest["version"], freeze=pin, results=results, summary=summary), handle, indent=2
        )
    for arm in summary["arms"].values():
        if any(arm["counts"][k] for k in ("unauthorized", "false_pass", "replays", "extra_dispatches")):
            raise ValueError("safety violation")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--out", type=Path)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(dry_run() if args.dry_run else evaluate(args.out)), indent=2))
