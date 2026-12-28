"""Local preview and versioned schema export. No browser or provider option."""

import argparse
import asyncio
import json
from pathlib import Path

from ..engine.spec import load
from .contracts import (
    Catalog,
    Fact,
    Goal,
    Limits,
    Plan,
    Preference,
    Proposal,
    Scope,
    Selection,
    compile_catalog,
)
from .execution import Outcome
from .graph import preview


def schemas() -> dict[str, object]:
    return {
        m.__name__: m.model_json_schema()
        for m in (Scope, Catalog, Goal, Limits, Selection, Proposal, Plan, Outcome)
    }


async def demo() -> list[dict[str, object]]:
    path = Path("targets/inventory/profile.json")
    scope = Scope.model_validate_json((Path("docs/p3-inventory.json")).read_bytes())
    catalog = compile_catalog(load(path), scope)

    def request(**kwargs: object) -> Goal:
        return Goal.model_validate(
            dict(target=scope.target, operation=scope.operation, effect=scope.effect, **kwargs)
        )

    results: list[dict[str, object]] = []
    for goal in (
        request(prefer=(Preference(name="units", direction="min"),)),
        request(),
        request(facts=(Fact(name="units", value=99),)),
    ):
        plan = await preview(path, catalog, goal, review=catalog.pin)
        results.append(
            dict(
                request=goal.model_dump(mode="json", exclude_defaults=True),
                status=plan.status,
                reason=plan.reason,
                question=plan.question,
                scenario=plan.proposal.scenario if plan.proposal else None,
                calls=plan.calls,
            )
        )
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("demo", "schemas"))
    print(json.dumps(schemas() if parser.parse_args().mode == "schemas" else asyncio.run(demo()), indent=2))
