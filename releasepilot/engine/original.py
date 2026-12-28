"""Original-operation proof. No interaction, approval or dispatch capabilities."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path
from typing import Any

from .budget import constrain, remaining
from .errors import EngineError, Refused
from .evidence import minimal, now
from .permissions import Grant, arguments, digest, storage
from .spec import HostedBoundary, Proof, Scenario, Target, inside, load


def _lookup(
    path: Path,
    proof: Proof,
    key: str,
    payload: dict[str, str | int],
    limit: int,
    boundary: HostedBoundary | None = None,
) -> dict[str, Any]:
    # Table and column identifiers are constrained by SqlName. Only values are bound.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=remaining(0.2))) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        constrain(db, limit, 2)
        db.execute("BEGIN")
        selection = "*"
        if boundary:
            fields = {proof.key, boundary.accepted_ms, *proof.identity, *proof.invariants}
            selection = ", ".join(f'"{name}"' for name in sorted(fields))
        rows = db.execute(
            f'SELECT {selection} FROM "{proof.table}" WHERE "{proof.key}"=? LIMIT 2', (key,)
        ).fetchall()
        if len(rows) != 1:
            raise Refused("ambiguous_identity" if rows else "not_visible", "no unique original row")
        row = dict(rows[0])
        if row.get(proof.key) != key:
            raise Refused("identity_mismatch", "unexpected stored key")
        if proof.document:
            body = json.loads(row[proof.document])
            if not isinstance(body, dict) or body.get(proof.key) != key:
                raise Refused("identity_mismatch", "unexpected document key")
            return body
        link = proof.link
        if link:
            expected = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
            if row.get(link.fingerprint) != expected:
                raise Refused("identity_mismatch", "request fingerprint mismatch")
            linked = db.execute(
                f'SELECT * FROM "{link.table}" WHERE "{link.primary}"=? LIMIT 2', (row[link.foreign],)
            ).fetchall()
            if len(linked) != 1 or linked[0][link.primary] != row[link.foreign]:
                raise Refused("identity_mismatch", "missing linked record")
            return dict(linked[0])
        return row


def verify_link(
    target: Target, scenario: Scenario, environ: Mapping[str, str], grant: Grant, observed: Any
) -> None:
    mutation = scenario.mutation
    if not mutation or not mutation.proof.link:
        raise Refused("invalid_link", "no linked proof")
    root, _ = storage(target, scenario, environ)
    proof = mutation.proof
    try:
        row = _lookup(
            inside(root, proof.database),
            proof,
            grant.key,
            arguments(scenario, grant.key, mutation.payload),
            target.profile.budgets.evidence_bytes,
        )
        key = row[mutation.proof.link.primary]
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise Refused("source_unavailable", "link unavailable") from exc
    if type(key) is not type(observed) or observed != key:
        raise Refused("identity_mismatch", "different linked record")


def assess(path: str, grant: Grant, record: dict[str, Any], environ: Mapping[str, str]) -> dict[str, Any]:
    result: dict[str, Any] = {
        "at": now(),
        "correlation_id": grant.key,
        "operation_id": grant.operation_id,
        "committed": False,
        "verdict": "inconclusive",
        "business": "unknown",
        "writes_dispatched": 0,
        "historical_failures": [a["id"] for a in record["assertions"] if a["result"] == "failed"],
    }
    try:
        target = load(path)
        if target.sha256 != grant.contract:
            raise Refused("contract_changed", "original source changed")
        scenario = target.scenario(grant.scenario)
        grant.validate_binding(target, scenario, environ)
        if record["correlation_id"] != grant.key or record["operation_id"] != grant.operation_id:
            raise Refused("identity_mismatch", "the journal and report disagree")
        mutation = scenario.mutation
        if not mutation:
            raise Refused("no_mutation", "there is no write to reconcile")
        root, _ = storage(target, scenario, environ)
        proof = mutation.proof
        boundary = target.profile.write_boundary
        row = _lookup(
            inside(root, proof.database),
            proof,
            grant.key,
            arguments(scenario, grant.key, mutation.payload),
            target.profile.budgets.evidence_bytes,
            boundary if isinstance(boundary, HostedBoundary) else None,
        )
        identity = arguments(scenario, grant.key, proof.identity)
        if any(type(row.get(k)) is not type(v) or row[k] != v for k, v in identity.items()):
            raise Refused("identity_mismatch", "business identity differs")
        if proof.link:
            receipt = [
                a["expected"]
                for a in record["assertions"]
                if a["evidence"] == "ui"
                and a["expected"] is not None
                and a["pointer"].endswith("/" + proof.link.primary)
            ]
            if receipt and receipt != [minimal(row[proof.link.primary])]:
                raise Refused("identity_mismatch", "receipt differs from the original")
        result["committed"] = True
        if isinstance(boundary, HostedBoundary):
            names = set(mutation.payload) | set(proof.invariants) | {boundary.accepted_ms}
            stamp = record.get("exchange_digest")
            if not stamp or not names <= row.keys():
                raise Refused("exchange_unproven", "no complete original exchange")
            if digest({k: row[k] for k in names}) != stamp:
                raise Refused("exchange_storage_conflict", "original projection changed")
        expected = arguments(scenario, grant.key, proof.invariants)
        if any(type(row.get(k)) is not type(v) for k, v in expected.items()):
            raise Refused("incomplete_proof", "required typed evidence is unavailable")
        failed = [k for k, v in expected.items() if row[k] != v]
        result.update(business="incorrect" if failed else "correct", failed_fields=failed)
        complete = {a["id"] for a in record["assertions"] if a["result"] != "indeterminate"}
        if not {a.id for a in scenario.assertions} <= complete:
            raise Refused("history_incomplete", "past assertions are unavailable")
        if failed or result["historical_failures"]:
            result.update(verdict="functional_regression", reason_code="original_invariant_failed")
        elif record["verdict"] == "pass":
            result.update(verdict="pass", reason_code="original_confirmed")
        else:
            result.update(reason_code="history_incomplete")
    except EngineError as exc:
        result["reason_code"] = exc.code
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RecursionError):
        result["reason_code"] = "source_unavailable"
    return result
