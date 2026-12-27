"""Read-only evidence adapters. Stored payloads are projected to what was asserted."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import sqlite3
import time
import uuid
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

import httpx

from .assertions import Evidence, present, same, value_at
from .budget import blocking, constrain, remaining
from .errors import ConfigError, EngineError
from .netpolicy import Pinned
from .spec import RestSource, SqliteSource, inside

SECRET_VALUE = re.compile(r"^[\x21-\x7e]{1,4096}$")


def now() -> str:
    return datetime.now(UTC).isoformat()


def render(template: str, values: Mapping[str, str], *, url: bool = False) -> str:
    def sub(match: re.Match[str]) -> str:
        value = values[match[1]]
        if url and value.strip(".") == "":
            raise EngineError("unsafe_path_value", "dot segments cannot fill a path")
        return quote(value, safe="") if url else value

    return re.sub(r"\{([^{}]*)\}", sub, template)


@dataclass(frozen=True)
class Context:
    run_id: str
    target_id: str
    scenario_id: str
    correlation_id: str | None
    values: Mapping[str, str]
    pin: Pinned | None
    workspace: Path | None
    max_bytes: int
    timeout: float
    environ: Mapping[str, str] = field(default_factory=lambda: os.environ)

    instance: str | None = None
    payload: Mapping[str, str | int] = field(default_factory=dict)
    dispatch_lower_bound: float | None = None

    def record(self, ref: str, adapter: str, kind: str, status: str, **extra: Any) -> Evidence:
        return Evidence.model_validate(
            {
                "evidence_id": f"ev_{uuid.uuid4().hex[:16]}",
                "ref": ref,
                "run_id": self.run_id,
                "target_id": self.target_id,
                "scenario_id": self.scenario_id,
                "adapter": adapter,
                "type": kind,
                "observed_at": now(),
                "correlation_id": self.correlation_id,
                "status": status,
                **extra,
            }
        )


class EvidenceAdapter(Protocol):
    async def collect(self, ref: str, source: Any, context: Context) -> Evidence: ...


def decode(body: bytes) -> Any:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        if len(dict(pairs)) != len(pairs):
            raise ValueError("duplicate field")
        return dict(pairs)

    def invalid(_: str) -> None:
        raise ValueError("invalid number")

    return json.loads(body, object_pairs_hook=unique, parse_constant=invalid)


async def fetch(
    pin: Pinned,
    path: str,
    headers: dict[str, str],
    limit: int,
    timeout: float,
    *,
    instance: str | None = None,
) -> tuple[int, bytes]:
    """GET against the checked address. Redirects are never followed; size is bounded."""
    timeout = remaining(timeout)
    headers = {**headers, "Host": pin.host_header, "Accept-Encoding": "identity"}
    async with httpx.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=False) as client:
        request = client.build_request(
            "GET", pin.url(path), headers=headers, extensions={"sni_hostname": pin.origin.host}
        )
        response = await client.send(request, stream=True)
        try:
            if instance and response.headers.get("X-RP-Instance") != instance:
                raise EngineError("instance_mismatch", "unattributed source")
            body = bytearray()
            if response.headers.get("Content-Encoding", "identity") != "identity":
                raise EngineError("unsupported_encoding", "identity encoding required")
            async for chunk in response.aiter_raw(chunk_size=min(limit + 1, 8192)):
                body += chunk
                if len(body) > limit:
                    raise EngineError("evidence_too_large", "response exceeds the evidence budget")
            return response.status_code, bytes(body)
        finally:
            await response.aclose()


def attributed(document: Any, source: RestSource | SqliteSource, context: Context) -> str | None:
    if not isinstance(document, dict):
        return "malformed_evidence"
    records = [document]
    if isinstance(source, RestSource) and source.collection is not None:
        rows = value_at(document, source.collection)
        if not isinstance(rows, list):
            return "malformed_evidence"
        if not rows:
            return "empty_collection"
        records = rows
    for row in records:
        for ptr, binding in source.identity.items():
            expected = (
                context.values.get("correlation_id")
                if binding == "key"
                else context.payload.get(binding.removeprefix("payload."))
            )
            value = value_at(row, ptr)
            if expected is None or type(value) is not type(expected) or value != expected:
                return "identity_mismatch"
    for ptr, kind in source.fields.items():
        if (
            type(value_at(document, ptr))
            is not {"object": dict, "array": list, "integer": int, "string": str}[kind]
        ):
            return "malformed_evidence"
    return None


class RestReadOnly:
    async def collect(self, ref: str, source: RestSource, context: Context) -> Evidence:
        policy = source.visibility
        start = time.monotonic()
        deadline = start + remaining(policy.seconds)
        if policy.anchor == "dispatch_lower_bound":
            anchor = context.dispatch_lower_bound
            if anchor is None or not math.isfinite(anchor) or anchor > start:
                return context.record(ref, "rest", "http", "unavailable", detail="anchor_unavailable")
            deadline = min(deadline, anchor + policy.seconds)
        for index in range(policy.reads):
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                async with asyncio.timeout(left):
                    item = await self._read(ref, source, context)
            except TimeoutError:
                break
            if time.monotonic() >= deadline:
                break
            item.provenance["reads"] = index + 1
            if (
                item.detail != "visibility_pending"
                or index + 1 >= policy.reads
                or deadline - time.monotonic() <= policy.delay
            ):
                return item
            try:
                async with asyncio.timeout(remaining(deadline - time.monotonic())):
                    await asyncio.sleep(policy.delay)
            except TimeoutError:
                break
        return context.record(ref, "rest", "http", "unavailable", detail="visibility_deadline")

    async def _read(self, ref: str, source: RestSource, context: Context) -> Evidence:
        if context.pin is None:
            raise EngineError("network_denied", "observation has no transport")
        path = render(source.path, context.values, url=True)
        provenance: dict[str, Any] = {"method": "GET"}

        def out(status: str, **extra: Any) -> Evidence:
            return context.record(ref, "rest", "http", status, provenance=provenance, **extra)

        headers = {"Accept": "application/json"}
        if source.bearer_env:
            token = context.environ.get(source.bearer_env, "")
            if not SECRET_VALUE.fullmatch(token):
                return out("unavailable", detail="secret_not_configured")
            headers["Authorization"] = f"Bearer {token}"
        try:
            status, body = await fetch(
                context.pin, path, headers, context.max_bytes, context.timeout, instance=context.instance
            )
        except httpx.HTTPError:
            return out("unavailable", detail="transport_error")
        except EngineError as exc:
            return out("unavailable", detail=exc.code)
        provenance["status"] = status
        provenance["sha256"] = hashlib.sha256(body).hexdigest()
        try:
            document = decode(body)
        except (ValueError, RecursionError):
            document = None
        if status in source.visibility.pending:
            return out("unavailable", detail="visibility_pending")
        for predicate in source.visibility.pending_when:
            if status == predicate.status:
                if document is None:
                    return out("unavailable", detail="invalid_json")
                actual = value_at(document, predicate.pointer)
                if type(actual) is not type(predicate.equals) or actual != predicate.equals:
                    return out("unavailable", detail="pending_marker_mismatch")
                return out("unavailable", detail="visibility_pending")
        marker = source.absent
        if (
            marker
            and status == marker.status
            and present(document, marker.pointer)
            and same(value_at(document, marker.pointer), marker.equals)
        ):
            return out("absent", detail="declared_absent")
        if status in (401, 403):
            return out("unavailable", detail="authentication_failed")
        if status != 200:
            return out("unavailable", detail="unexpected_status")
        if document is None:
            return out("unavailable", detail="invalid_json")
        error = attributed(document, source, context)
        if error:
            if error == "empty_collection":
                return out("absent", detail=error)
            return out("unavailable", detail=error)
        return out("observed", payload=document)


class SqliteReadOnly:
    """For local and test fixtures. Opens read-only and looks up one row by one key."""

    async def collect(self, ref: str, source: SqliteSource, context: Context) -> Evidence:
        return await blocking(self._lookup, ref, source, context)

    def _lookup(self, ref: str, source: SqliteSource, context: Context) -> Evidence:
        provenance: dict[str, Any] = {}

        def out(status: str, **extra: Any) -> Evidence:
            return context.record(ref, "sqlite", "application_state", status, provenance=provenance, **extra)

        if context.workspace is None:
            return out("unavailable", detail="workspace_not_configured")
        try:
            path = inside(context.workspace, source.database)
        except ConfigError as exc:
            return out("unavailable", detail=exc.code)
        if not path.is_file():
            return out("unavailable", detail="database_missing")
        key = render(source.key, context.values)
        try:
            with closing(
                sqlite3.connect(
                    f"{path.resolve().as_uri()}?mode=ro",
                    uri=True,
                    timeout=remaining(min(0.2, context.timeout)),
                )
            ) as db:
                constrain(db, context.max_bytes, context.timeout)
                columns = {r[1] for r in db.execute(f'PRAGMA table_info("{source.table}")')}
                if not {*source.columns, source.key_column} <= columns:
                    return out("unavailable", detail="schema_mismatch")
                selected = ", ".join(f'"{c}"' for c in source.columns)
                rows = db.execute(  # identifiers are pattern-validated, the value is bound
                    f'SELECT "{source.key_column}", {selected} FROM "{source.table}" '
                    f'WHERE "{source.key_column}" = ? LIMIT 2',
                    (key,),
                ).fetchall()
        except sqlite3.Error:
            return out("unavailable", detail="database_error")
        if not rows:
            return out("absent", detail="no_row")
        if len(rows) > 1:
            return out("unavailable", detail="ambiguous_rows")
        if rows[0][0] != key:
            return out("unavailable", detail="identity_mismatch")
        payload = dict(zip(source.columns, rows[0][1:], strict=True))
        error = attributed(payload, source, context)
        if error:
            return out("unavailable", detail=error)
        encoded = json.dumps(payload, sort_keys=True, default=str)
        if len(encoded) > context.max_bytes:
            return out("unavailable", detail="evidence_too_large")
        provenance["sha256"] = hashlib.sha256(encoded.encode()).hexdigest()
        return out("observed", payload=json.loads(encoded))


ADAPTERS: dict[str, EvidenceAdapter] = {"rest": RestReadOnly(), "sqlite": SqliteReadOnly()}


def minimal(value: Any) -> Any:
    if isinstance(value, (list, dict)):
        return len(value)
    if isinstance(value, str):
        return {"sha256": hashlib.sha256(value.encode()).hexdigest()}
    return value


def project(item: Evidence, pointers: set[str]) -> Evidence:
    """Keep only asserted values, so reports do not accumulate unrelated records."""
    if item.payload is None:
        return item
    kept = {}
    for pointer in sorted(pointers):
        if present(item.payload, pointer):
            v = value_at(item.payload, pointer)
            kept[pointer] = minimal(v)
    return item.model_copy(update={"payload": kept})
