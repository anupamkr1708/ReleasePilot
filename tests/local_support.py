"""Shared helpers for the local-inference tests."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

from releasepilot.local.config import Config, load_config

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "eval/local/runtime.json"


def fake_binary(directory: Path, *extra: str) -> Path:
    """An executable that `exec`s the fake, so the started PID owns the socket."""
    directory.mkdir(parents=True, exist_ok=True)
    wrapper = directory / "llama-server"
    fake = ROOT / "tests/fake_llama_server.py"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake}" {" ".join(extra)} "$@"\n')
    wrapper.chmod(0o755)
    return wrapper


def fake_model(path: Path, mode: str = "first", record: Path | None = None, rows_only: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    spec = {"mode": mode, "record": str(record) if record else None, "rows_only": rows_only}
    path.write_text(json.dumps(spec))
    return path


def config(model: Path | None = None, **limits: float) -> Config:
    """The reviewed config, optionally pinned to a fake model and given test limits."""
    base = load_config(CONFIG)
    update: dict[str, object] = {
        "limits": base.limits.model_copy(update={"memory_start_mib": 1, "memory_floor_mib": 1, **limits})
    }
    if model:
        data = model.read_bytes()
        update["model"] = base.model.model_copy(
            update={"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
        )
    return base.model_copy(update=update)


def processes_under(directory: Path) -> list[int]:
    """Processes whose command line mentions this test's directory, so other tests cannot interfere."""
    found = []
    for entry in Path("/proc").glob("[0-9]*"):
        try:
            if str(directory).encode() in (entry / "cmdline").read_bytes():
                found.append(int(entry.name))
        except OSError:
            continue
    return found


def records(path: Path, kind: str) -> list:
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    return [r["value"] for r in rows if r["kind"] == kind]
