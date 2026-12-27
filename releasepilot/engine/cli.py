"""``releasepilot target ...``: configuration-driven verification."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import sys
from pathlib import Path
from typing import Any

from ..files import home
from . import recovery
from . import report as reports
from .budget import active_command, blocking
from .errors import EngineError
from .netpolicy import pin
from .service import Service
from .spec import json_schemas, load
from .store import retention_days

EXIT_OK, EXIT_INCIDENT, EXIT_ERROR, EXIT_INCONCLUSIVE = 0, 1, 2, 3


def register(subparsers: Any) -> None:
    root = subparsers.add_parser("target", help="verify any application described by a target profile")
    sub = root.add_subparsers(dest="target_cmd", required=True)
    s = sub.add_parser("validate", help="load a profile and its contracts; check destinations")
    s.add_argument("profile")
    s = sub.add_parser("verify")
    s.add_argument("profile")
    s.add_argument("scenario")
    s.add_argument("--grant", required=True, help="pre-issued single-use operator grant ID")
    sub.add_parser("pending", help="list unresolved business runs")
    for verb in ("observe", "review", "show", "approve", "reject", "execute", "reconcile", "reverify"):
        s = sub.add_parser(verb)
        s.add_argument("run_id")
        if verb == "approve":
            s.add_argument("--digest", required=True, help="digest of the proposal you reviewed")
        if verb in ("approve", "reject"):
            s.add_argument("--operator", default=None)
        if verb == "show":
            s.add_argument("--json", action="store_true")
    s = sub.add_parser("purge", help="delete old run records")
    s.add_argument("--older-than-days", type=float, required=True)
    for command in ("backup", "check-backup", "restore"):
        s = sub.add_parser(command)
        s.add_argument("archive", type=Path)
        if command == "restore":
            s.add_argument("destination", type=Path)
    sub.add_parser("schema", help="print the profile and scenario JSON Schemas")


def exit_code(document: dict[str, Any]) -> int:
    if document["verdict"] == "pass":
        return EXIT_OK
    return EXIT_INCONCLUSIVE if document["verdict"] == "inconclusive" else EXIT_INCIDENT


@active_command
async def _dispatch(a: argparse.Namespace) -> int:
    if a.target_cmd == "schema":
        print(json.dumps(json_schemas(), indent=2))
        return EXIT_OK
    if a.target_cmd == "validate":
        target = load(a.profile)
        pins = pin(target.profile.connection, target.profile.target.environment)
        print(
            json.dumps(
                {
                    "target": target.profile.target.id,
                    "contract_sha256": target.sha256,
                    "scenarios": sorted(target.scenarios),
                    "destinations": {str(p.origin): p.address for p in pins},
                },
                indent=2,
            )
        )
        return EXIT_OK
    if a.target_cmd == "purge":
        retention_days(a.older_than_days)
    if a.target_cmd in ("backup", "check-backup", "restore"):
        if a.target_cmd == "backup":
            result = await blocking(recovery.backup, home(), a.archive)
        elif a.target_cmd == "check-backup":
            result = await blocking(recovery.verify, a.archive)
        else:
            result = await blocking(recovery.restore, a.archive, a.destination)
        print(json.dumps(result))
        return EXIT_OK
    service = await blocking(Service, home())
    if a.target_cmd == "pending":
        print(json.dumps(service.unfinished))
        return EXIT_OK
    if a.target_cmd == "purge":
        print(json.dumps({"removed": service.purge(a.older_than_days)}))
        return EXIT_OK
    if a.target_cmd == "review":
        print(service.review(a.run_id), end="")
        return EXIT_OK
    if a.target_cmd == "verify":
        document = await service.verify(a.profile, a.scenario, grant_id=a.grant)
    elif a.target_cmd == "observe":
        document = service.reconcile_business(a.run_id)
    elif a.target_cmd == "show":
        document = service.report(a.run_id)
    elif a.target_cmd == "approve":
        document = service.approve(a.run_id, a.digest, a.operator or getpass.getuser())
    elif a.target_cmd == "reject":
        document = service.reject(a.run_id, a.operator or getpass.getuser())
    elif a.target_cmd == "execute":
        document = await service.execute(a.run_id)
    elif a.target_cmd == "reconcile":
        document = service.reconcile(a.run_id)
    else:
        document = await service.reverify(a.run_id)
    if a.target_cmd == "show" and a.json:
        view = reports.public(document)
        if view["approval"]:
            # The explicitly requested local audit includes the deciding operator.
            view["approval"]["decided_by"] = document["approval"]["decided_by"]
        print(json.dumps(view, indent=2))
    else:
        print(reports.summary(document))
    if a.target_cmd == "verify":
        return exit_code(document)
    if a.target_cmd == "observe":
        return EXIT_OK if document["original_verification"]["verdict"] == "pass" else EXIT_INCONCLUSIVE
    if a.target_cmd in ("execute", "reverify"):
        return EXIT_OK if document["recovery"] in ("succeeded", "recovered_unattributed") else EXIT_INCIDENT
    return EXIT_OK


def run(a: argparse.Namespace) -> int:
    try:
        return asyncio.run(_dispatch(a))
    except EngineError as exc:
        print(exc.code, file=sys.stderr)
        return EXIT_ERROR
