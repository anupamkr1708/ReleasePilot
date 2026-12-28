"""Trusted operator library for a single disposable, in-process ASGI application.

The operator supplies a reviewed callable, never an import name from a profile.
The application has no other listener or writer. All GET handlers must be safe.
"""

from __future__ import annotations

import hashlib
import operator
import os
import socket
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import uvicorn
from starlette.requests import Request
from starlette.responses import Response

from .errors import EngineError, Refused
from .evidence import decode, render
from .permissions import Grant, arguments, digest
from .spec import HostedBoundary, RestSource, Scenario, Target, load
from .store import Store


def require(ok: bool, code: str = "generation_unavailable") -> None:
    if not ok:
        raise Refused(code, "controlled application boundary unavailable")


def document(raw: bytes, size: int, fields: dict[str, str | int], clock: str | None = None) -> dict[str, Any]:
    """An exact flat UTF-8 object. No JSON auto-detection, numeric coercion or arbitrary nesting."""
    if not 0 < len(raw) <= size:
        raise ValueError("size")
    raw.decode("utf-8", errors="strict")
    if raw.startswith(b"\xef\xbb\xbf") or b"\0" in raw:
        raise ValueError("encoding")
    data = decode(raw)
    if type(data) is not dict or set(data) != set(fields) | ({clock} if clock else set()):
        raise ValueError("shape")
    if any(type(data[k]) is not type(v) or data[k] != v for k, v in fields.items()):
        raise ValueError("identity")
    if clock and (type(data[clock]) is not int or not 0 < data[clock] < 2**53):
        raise ValueError("clock")
    return data


def length(headers: list[tuple[bytes, bytes]], limit: int) -> int:
    def values(key: bytes) -> list[bytes]:
        return [v for k, v in headers if k.lower() == key]

    sizes = values(b"content-length")
    if (
        values(b"content-type") != [b"application/json"]
        or values(b"transfer-encoding")
        or values(b"content-encoding")
        or len(sizes) != 1
        or not sizes[0].isdigit()
        or len(sizes[0]) > 5
        or not 0 < int(sizes[0]) <= limit
    ):
        raise ValueError("framing")
    return int(sizes[0])


class Generation:
    """Private capability held by the supervising Python process, never serialized."""

    def __init__(self, app: Any, sock: socket.socket, workspace: Path, database: str):
        self._app = app
        self._socket = sock
        self._address = sock.getsockname()
        self.origin = "http://127.0.0.1:" + str(self._address[1])
        self.identity = "g" + uuid.uuid4().hex
        self._generation_id = self.identity
        self._pid = os.getpid()
        self._root = workspace
        self._db = database
        self._files = self._stat()
        self._lock = threading.Lock()
        self._grant: Grant | None = None
        self._run: str | None = None
        self._closed = False
        self._wire: tuple[str, str, int] | None = None
        self.projection: str | None = None
        self.attempts = self.admitted = self.reads = 0
        self._server = uvicorn.Server(
            uvicorn.Config(
                self,
                interface="asgi3",
                lifespan="off",
                ws="none",
                access_log=False,
                log_config=None,
                proxy_headers=False,
                timeout_graceful_shutdown=2,
            )
        )
        self._thread = threading.Thread(
            target=self._server.run, kwargs={"sockets": [sock.dup()]}, daemon=True
        )

    def _stat(self) -> tuple[tuple[int, int], ...]:
        paths = (self._root, self._root / self._db)
        require(
            self._root.is_absolute()
            and self._root.is_dir()
            and paths[1].is_file()
            and paths[1].stat().st_nlink == 1
            and all(p.resolve() == p for p in paths)
        )
        return tuple((p.stat().st_dev, p.stat().st_ino) for p in paths)

    def live(self) -> None:
        try:
            require(
                not self._closed
                and self._pid == os.getpid()
                and self._thread.is_alive()
                and self._server.started
                and operator.is_(self._server.config.app, self)
                and not self._server.should_exit
                and self.identity == self._generation_id
                and self._address[0] == "127.0.0.1"
                and self.origin == "http://127.0.0.1:" + str(self._address[1])
                and self._socket.getsockname() == self._address
                and self._socket.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN) == 1
                and self._stat() == self._files
            )
        except OSError as e:
            raise Refused("generation_unavailable", "owner resources changed") from e

    def authorize(self, store: Store, path: Path, scenario_id: str, *, review: str, ttl: float) -> str:
        """One explicit trusted operator decision. No profile-provided registration."""
        with self._lock:
            self.live()
            require(self._grant is None, "generation_spent")
            target = load(path)
            p = target.profile
            b = p.write_boundary
            sc = target.scenario(scenario_id)
            m = sc.mutation
            if not isinstance(b, HostedBoundary) or not m or not p.workspace_env:
                raise Refused("wrong_authority", "hosted contract required")
            require(
                target.sha256 == review
                and p.target.instance == self.identity
                and p.connection.base_url == self.origin
                and self._db == m.proof.database,
                "not_reviewed",
            )
            env = {p.workspace_env: str(self._root)}
            grant = Grant.issue(target, sc, env, ttl)
            self._path = path.resolve()
            self._env = env
            self._store = store
            self._journal = store.path.stat()
            self._policy = b
            self._route = m.path
            self._payload = arguments(sc, grant.key, m.payload)
            self._extra = arguments(sc, grant.key, m.proof.invariants)
            require(
                bool(self._payload[b.business_key])
                and self._payload[b.business_key] not in (grant.operation_id, grant.key),
                "identity_collision",
            )
            require(len(json_bytes(self._payload)) <= b.max_bytes, "payload_too_large")
            self._status = next(
                a.expected
                for a in sc.assertions
                if a.evidence.startswith("response:") and a.pointer == "/status"
            )
            values = {"correlation_id": grant.key, **{"input." + k: v for k, v in sc.inputs.items()}}
            self.entry = sc.entry
            if sc.correlation.query_param:
                self.entry += "?" + urlencode({sc.correlation.query_param: grant.key})
            self._reads = {self.entry}
            if p.health:
                self._reads.add(p.health.path)
            for source in p.evidence_sources:
                if isinstance(source, RestSource):
                    self._reads.add(render(source.path, values, url=True))
            store.require_live()
            store.issue(grant)
            self._grant = grant
            return grant.grant_id

    def check(
        self, target: Target, scenario: Scenario, env: Mapping[str, str], store: Store, gid: str
    ) -> None:
        self.live()
        grant = self._grant
        if not grant or grant.grant_id != gid or store is not self._store:
            raise Refused("wrong_authority", "operator registration missing")
        require(
            os.path.samestat(self._journal, store.path.stat())
            and grant.instance == self.identity
            and target.profile.connection.base_url == self.origin
        )
        grant.validate_binding(target, scenario, env)

    def arm(self, run: str, grant: Grant) -> None:
        with self._lock:
            self.live()
            require(self._grant == grant and not self._run and self.attempts == 0, "grant_spent")
            grant.check_time()
            self._run = run

    def disarm(self) -> None:
        with self._lock:
            self._run = None

    def _admit(self, raw: bytes) -> None:
        with self._lock:
            g = self._grant
            if not g or not self._run or self.admitted or self.attempts != 1:
                raise Refused("not_armed", "no single dispatch")
            row = self._store.business(self._run)
            require(
                bool(
                    row
                    and row["spent"]
                    and row["state"] == "dispatch_intent"
                    and row["grant"] == g
                    and row["operation_id"] == g.operation_id
                )
            )
            t = load(self._path)
            self.check(t, t.scenario(g.scenario), self._env, self._store, g.grant_id)
            require(digest(document(raw, self._policy.max_bytes, self._payload)) == g.payload_digest)
            g.check_time()
            self.admitted += 1

    def corroborate(self, wire: dict[str, Any]) -> str:
        self.live()
        require(
            self.attempts == self.admitted == 1
            and self._wire is not None
            and self._wire == (wire.get("request"), wire.get("response"), wire.get("status"))
            and wire.get("exchange") != self._payload[self._policy.business_key]
            and self.projection is not None,
            "exchange_unproven",
        )
        return str(self.projection)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        """Deny by default. No discovery, observer endpoints or extra HTTP headers."""
        try:
            self.live()
            req = Request(scope, receive)
            require(self._grant is not None and req.headers.getlist("host") == [self.origin[7:]])
            path = scope["raw_path"].decode("ascii")
            query = scope["query_string"].decode("ascii")
            if req.method == "GET":
                require(path + ("?" + query if query else "") in self._reads)
                grant = self._grant
                assert grant is not None
                if not self.admitted:
                    grant.check_time()
                t = load(self._path)
                self.check(t, t.scenario(grant.scenario), self._env, self._store, grant.grant_id)
                self.reads += 1

                async def checked_send(event: dict[str, Any]) -> None:
                    if event["type"] == "http.response.start":
                        self.live()
                        require(not 300 <= event["status"] < 400)
                    await send(event)

                await self._app(scope, receive, checked_send)
                return
            self.attempts += 1
            require(
                req.method == "POST"
                and path == self._route
                and not query
                and req.headers.getlist("origin") == [self.origin]
                and not any(
                    k in req.headers
                    for k in ("cookie", "authorization", "idempotency-key", "proxy-authorization")
                )
            )
            size = length(scope["headers"], self._policy.max_bytes)
            buf = bytearray()
            async for part in req.stream():
                require(len(buf) + len(part) <= size)
                buf.extend(part)
            require(len(buf) == size)
            raw = bytes(buf)
            self._admit(raw)
        except (EngineError, ValueError, RecursionError, OSError):
            await Response(status_code=403)(scope, receive, send)
            return
        delivered = False

        async def original() -> Any:
            nonlocal delivered
            if delivered:
                return await receive()
            delivered = True
            return {"type": "http.request", "body": raw, "more_body": False}

        start: dict[str, Any] = {}

        async def observe(event: dict[str, Any]) -> None:
            if event["type"] == "http.response.start":
                start.update(event)
                return
            # Only a single explicitly framed response is eligible. No redirects.
            body = event.get("body", b"")
            try:
                require(
                    event["type"] == "http.response.body"
                    and not event.get("more_body")
                    and start.get("status") == self._status
                    and not self._wire
                )
                require(length(start["headers"], self._policy.max_bytes) == len(body))
                data = document(
                    body, self._policy.max_bytes, self._payload | self._extra, self._policy.accepted_ms
                )
                self.live()
                self.projection = digest(data)
                self._wire = (
                    hashlib.sha256(raw).hexdigest(),
                    hashlib.sha256(body).hexdigest(),
                    start["status"],
                )
            except (EngineError, ValueError, RecursionError):
                await Response(status_code=502)(scope, receive, send)
                return
            await send(start)
            await send(event)

        await self._app(scope, original, observe)


def json_bytes(data: dict[str, Any]) -> bytes:
    import json

    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()


@contextmanager
def host(factory: Callable[[Path], Any], workspace: Path, database: str) -> Iterator[Generation]:
    """Start only reviewed code in an operator-owned, new workspace. No attach by URL/PID."""
    import re

    require(bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*[.]sqlite", database)))
    workspace.mkdir(mode=0o700)
    app = factory(workspace)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(8)
        g = Generation(app, sock, workspace, database)
        g._thread.start()
        try:
            until = time.monotonic() + 8
            while not g._server.started and time.monotonic() < until and g._thread.is_alive():
                time.sleep(0.01)
            g.live()
            yield g
        finally:
            g._closed = True
            g.disarm()
            g._server.should_exit = True
            g._thread.join(5)
            require(not g._thread.is_alive(), "generation_shutdown_failed")
