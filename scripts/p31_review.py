"""Separate operator-only review of a frozen public request. No CLI for execution or activation."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from releasepilot.planning.contracts import Catalog, Goal, current, ensure
from releasepilot.semantic.boundary import Permit, request_live, review
from scripts.p31_protocol import budget, check, manifest, static


@dataclass(frozen=True)
class Outbound:
    permit: Permit
    template: str


async def prepare(path: Path, catalog: Catalog, goal: Goal, slot: str, *, catalog_review: str) -> Outbound:
    """Resolve the row only from the frozen roster. Reject case substitution and any catalog edit."""
    current(path, catalog, catalog_review)
    b = await budget()
    ensure(slot in b.rows, "not_semantic")
    case = next(x for x in manifest().cases if x.key == slot)
    _, original = static(case)
    ensure(
        case.goal == goal and catalog.scope == original.scope and catalog.entries == original.entries,
        "wrong_public_input",
    )
    p, template = review(catalog, goal, b, slot, live=True)
    return Outbound(p, template)


async def submit(path: Path, catalog: Catalog, goal: Goal, approved: Permit, *, owner_digest: str) -> None:
    """Deny by construction until independent process, spend and usage enforcement exist."""
    ensure(approved.freeze == check(), "stale_freeze")
    fresh = await prepare(path, catalog, goal, approved.slot, catalog_review=approved.catalog)
    ensure(approved == fresh.permit, "changed_approval")
    request_live(fresh.permit, owner_digest=owner_digest)
