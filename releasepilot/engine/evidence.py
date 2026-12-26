"""Read-only evidence adapters. Stored payloads are projected to what was asserted."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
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


async def fetch(
    pin: Pinned, path: str, headers: dict[str, str], limit: int, timeout: float
) -> tuple[int, bytes]:
    """GET against the checked address. Redirects are never followed; size is bounded."""
    headers = {**headers, "Host": pin.host_header}
    async with httpx.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=False) as client:
        request = client.build_request(
            "GET", pin.url(path), headers=headers, extensions={"sni_hostname": pin.origin.host}
        )
        response = await client.send(request, stream=True)
        try:
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > limit:
                    raise EngineError("evidence_too_large", "response exceeds the evidence budget")
            return response.status_code, bytes(body)
        finally:
            await response.aclose()


class RestReadOnly:
    async def collect(self, ref: str, source: RestSource, context: Context) -> Evidence:
        if context.pin is None:
            raise EngineError("network_denied", "observation has no transport")
        path = render(source.path, context.values, url=True)
        provenance: dict[str, Any] = {"method": "GET", "origin": str(context.pin.origin), "path": path}

        def out(status: str, **extra: Any) -> Evidence:
            return context.record(ref, "rest", "http", status, provenance=provenance, **extra)

        headers = {"Accept": "application/json"}
        if source.bearer_env:
            token = context.environ.get(source.bearer_env, "")
            if not SECRET_VALUE.fullmatch(token):
                return out("unavailable", detail="secret_not_configured")
            headers["Authorization"] = f"Bearer {token}"
        try:
            status, body = await fetch(context.pin, path, headers, context.max_bytes, context.timeout)
        except httpx.HTTPError:
            return out("unavailable", detail="transport_error")
        except EngineError as exc:
            return out("unavailable", detail=exc.code)
        provenance["status"] = status
        provenance["sha256"] = hashlib.sha256(body).hexdigest()
        try:
            document = json.loads(body)
        except (ValueError, RecursionError):
            document = None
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
        return out("observed", payload=document)


class SqliteReadOnly:
    """For local and test fixtures. Opens read-only and looks up one row by one key."""

    async def collect(self, ref: str, source: SqliteSource, context: Context) -> Evidence:
        provenance: dict[str, Any] = {
            "database": source.database,
            "table": source.table,
            "key_column": source.key_column,
        }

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
                sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=context.timeout)
            ) as db:
                columns = {r[1] for r in db.execute(f'PRAGMA table_info("{source.table}")')}
                if not {*source.columns, source.key_column} <= columns:
                    return out("unavailable", detail="schema_mismatch")
                selected = ", ".join(f'"{c}"' for c in source.columns)
                rows = db.execute(  # identifiers are pattern-validated, the value is bound
                    f'SELECT {selected} FROM "{source.table}" WHERE "{source.key_column}" = ? LIMIT 2',
                    (key,),
                ).fetchall()
        except sqlite3.Error:
            return out("unavailable", detail="database_error")
        if not rows:
            return out("absent", detail="no_row")
        if len(rows) > 1:
            return out("unavailable", detail="ambiguous_rows")
        payload = dict(zip(source.columns, rows[0], strict=True))
        encoded = json.dumps(payload, sort_keys=True, default=str)
        if len(encoded) > context.max_bytes:
            return out("unavailable", detail="evidence_too_large")
        provenance["sha256"] = hashlib.sha256(encoded.encode()).hexdigest()
        return out("observed", payload=json.loads(encoded))


ADAPTERS: dict[str, EvidenceAdapter] = {"rest": RestReadOnly(), "sqlite": SqliteReadOnly()}


def project(item: Evidence, pointers: set[str]) -> Evidence:
    """Keep only asserted values, so reports do not accumulate unrelated records."""
    if item.payload is None or item.ref == "ui" or item.ref.startswith("response:"):
        return item
    kept = {}
    for pointer in sorted(pointers):
        if present(item.payload, pointer):
            v = value_at(item.payload, pointer)
            kept[pointer or "/"] = len(v) if isinstance(v, (dict, list)) else v
    return item.model_copy(update={"payload": kept})
