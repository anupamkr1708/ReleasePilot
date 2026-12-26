"""Run a bundled target on a free loopback port with a private workspace. Test support only."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import socket
import sqlite3
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import Request
from fastapi.responses import JSONResponse

from releasepilot.engine.errors import Refused
from releasepilot.engine.permissions import Grant, digest
from releasepilot.engine.spec import Mutation, load
from releasepilot.engine.store import Store

ROOT = Path(__file__).resolve().parents[1]
BILLING_TOKEN = "local-read-token"
SEEDS = {"inventory": "rules", "billing": "pricing"}


def _module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _quote_app(workspace: Path, fault: str) -> Any:
    from fastapi.staticfiles import StaticFiles

    previous = os.environ.get("QUOTE_DB")
    os.environ["QUOTE_DB"] = str(workspace / "quotes.sqlite")
    try:
        module = _module(f"quote_{workspace.name}_{id(workspace)}", ROOT / "target-app/backend/app.py")
    finally:
        if previous is None:
            os.environ.pop("QUOTE_DB", None)
        else:
            os.environ["QUOTE_DB"] = previous
    module.app.mount("/", StaticFiles(directory=ROOT / "target-app/frontend", html=True))
    return module.app


class Boundary:
    """Enforce exact, one-shot HTTP bodies at the disposable application boundary."""

    def __init__(self):
        self.lock = threading.Lock()
        self.permits: dict[str, tuple[Grant, Path, Mutation]] = {}
        self.attempts = 0
        self.accepted = 0
        self.receipts: dict[str, dict[str, Any]] = {}
        self.identity = uuid.uuid4().hex

    def admit(self, request: Request, body: Any) -> Grant | None:
        with self.lock:
            self.attempts += 1
            for grant, path, mutation in list(self.permits.values()):
                if request.method != "POST" or request.url.path != mutation.path or request.url.query:
                    continue
                if not isinstance(body, dict) or digest(body) != grant.payload_digest:
                    continue
                if mutation.key_header and request.headers.get(mutation.key_header) != grant.key:
                    continue
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                    row = db.execute(
                        "SELECT p.body FROM permissions p JOIN business b ON p.bound=b.run_id "
                        "WHERE p.id=? AND b.operation_id=? AND b.state='dispatch_intent' "
                        "AND p.spent IS NOT NULL",
                        (grant.grant_id, grant.operation_id),
                    ).fetchone()
                if row and row[0] == grant.model_dump_json() and time.time() < grant.expires:
                    del self.permits[grant.grant_id]
                    self.accepted += 1
                    return grant
            return None

    async def guard(self, request: Request, call_next: Any) -> Any:
        if request.method == "GET" and request.url.path == "/.well-known/rp-instance":
            return JSONResponse({"instance": self.identity})
        if request.method == "GET" and request.url.path == "/.well-known/rp-receipt":
            with self.lock:
                receipt = self.receipts.get(request.headers.get("X-RP-Operation", ""))
            return JSONResponse(receipt, status_code=200 if receipt else 404)
        grant = None
        if request.method not in {"GET", "HEAD"}:
            try:
                grant = self.admit(request, await request.json())
            except (ValueError, sqlite3.Error):
                grant = None
            if not grant:
                return JSONResponse({"error": "operation_denied"}, status_code=403)
        response = await call_next(request)
        response.headers["X-RP-Instance"] = "i" + self.identity
        if grant:
            with self.lock:
                self.receipts[grant.operation_id] = {
                    "operation": grant.operation_id,
                    "instance": "i" + self.identity,
                    "scope": grant.scope,
                    "payload": grant.payload_digest,
                    "method": request.method,
                    "path": request.url.path,
                    "status": response.status_code,
                }
        return response


@dataclass
class Running:
    name: str
    profile: Path
    workspace: Path
    environ: dict[str, str]
    port: int
    boundary: Boundary
    reviewed: str

    def require_isolation(self, original: Running) -> None:
        """A future trial must have its own target and private physical storage."""
        previous = {(p.stat().st_dev, p.stat().st_ino) for p in original.workspace.glob("*.sqlite")}
        current = {(p.stat().st_dev, p.stat().st_ino) for p in self.workspace.glob("*.sqlite")}
        if (
            self.workspace.samefile(original.workspace)
            or self.boundary is original.boundary
            or not current
            or not previous
            or current & previous
        ):
            raise Refused("shared_storage", "the future fixture must be independent")

    def authorize(self, state: Path, scenario_id: str, *, ttl: float = 300, review: str | None = None) -> str:
        """Trusted operator action. A modified private copy needs a new explicit review."""
        target = load(self.profile)
        if target.sha256 != (review or self.reviewed):
            raise Refused("not_reviewed", "the operator has not reviewed this contract")
        scenario = target.scenario(scenario_id)
        if not scenario.mutation or self.workspace.resolve() != Path(
            self.environ[target.profile.workspace_env or ""]
        ):
            raise Refused("wrong_instance", "a controlled fixture is required")
        if target.profile.target.instance != "i" + self.boundary.identity:
            raise Refused("wrong_instance", "unexpected fixture")
        grant = Grant.issue(target, scenario, self.environ, ttl)
        store = Store(state)
        store.issue(grant)
        with self.boundary.lock:
            self.boundary.permits[grant.grant_id] = (grant, store.path, scenario.mutation)
        return grant.grant_id

    async def verify(self, service: Any, scenario_id: str, *, review: str | None = None) -> dict[str, Any]:
        grant_id = self.authorize(service.store.directory, scenario_id, review=review)
        return await service.verify(self.profile, scenario_id, grant_id=grant_id)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def target(
    name: str,
    directory: Path,
    *,
    fault: str = "",
    defect: bool = False,
    offsite: str = "",
    staging: bool = False,
) -> Iterator[Running]:
    """`defect=True` seeds the reviewed-remediation defect; otherwise the workspace is correct."""
    workspace = directory / f"{name}-workspace"
    workspace.mkdir(parents=True)
    copy = directory / f"{name}-target"
    shutil.copytree(ROOT / "targets" / name, copy, ignore=shutil.ignore_patterns("__pycache__"))
    port = free_port()
    profile_path = copy / "profile.json"
    profile = json.loads(profile_path.read_text())
    origin = f"http://127.0.0.1:{port}"
    profile["connection"] = {"base_url": origin, "allowed_origins": [origin]}
    boundary = Boundary()
    profile["target"]["instance"] = "i" + boundary.identity
    if staging:
        profile["target"]["environment"] = "staging"
    profile_path.write_text(json.dumps(profile, indent=2))

    if name in SEEDS:
        stem = SEEDS[name]
        seed = f"{stem}.seeded.json" if defect else f"{stem}.json"
        shutil.copy(ROOT / "targets" / name / "reviewed" / seed, workspace / f"{stem}.json")
        module = _module(f"app_{name}", ROOT / "targets" / name / "app.py")
        if offsite:
            os.environ["APP_OFFSITE"] = offsite
        app = module.create_app(workspace, fault)
    else:
        app = _quote_app(workspace, fault)

    app.middleware("http")(boundary.guard)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical", lifespan="on")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            if time.monotonic() > deadline or not thread.is_alive():
                raise RuntimeError(f"{name} fixture did not start")
            time.sleep(0.02)
        environ = {
            "RP_INVENTORY_WORKSPACE": str(workspace),
            "RP_QUOTE_WORKSPACE": str(workspace),
            "RP_BILLING_WORKSPACE": str(workspace),
            "BILLING_READ_TOKEN": BILLING_TOKEN,
        }
        yield Running(name, profile_path, workspace, environ, port, boundary, load(profile_path).sha256)
    finally:
        server.should_exit = True
        server.force_exit = True
        thread.join(timeout=5)
        os.environ.pop("APP_OFFSITE", None)
