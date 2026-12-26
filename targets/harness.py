"""Run a bundled target on a free loopback port with a private workspace. Test support only."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import socket
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import uvicorn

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


@dataclass
class Running:
    name: str
    profile: Path
    workspace: Path
    environ: dict[str, str]
    port: int


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def target(
    name: str, directory: Path, *, fault: str = "", defect: bool = False, offsite: str = ""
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
            "RP_BILLING_WORKSPACE": str(workspace),
            "BILLING_READ_TOKEN": BILLING_TOKEN,
        }
        yield Running(name, profile_path, workspace, environ, port)
    finally:
        server.should_exit = True
        server.force_exit = True
        thread.join(timeout=5)
        os.environ.pop("APP_OFFSITE", None)
