"""One cold load and two requests on neutral synthetic text. Measures the runtime, not accuracy."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .config import Config, sha256_file
from .resources import Sampler, competing_processes, memory
from .runtime import LocalError, Server, inspect_runtime

SYSTEM = "You label paint samples. Reply with one JSON object."
USER = "Pick the blue sample. Sample a1 is blue. Sample b2 is green."
GRAMMAR = r'root ::= "{\"sample\":\"" ("a1" | "b2") "\"}"'


def write_new(path: Path, document: dict[str, Any]) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(document, handle, indent=2, sort_keys=True)
        handle.write("\n")


def host_refusal(config: Config, busy: Callable[[], list[tuple[int, str]]] | None = None) -> str:
    """Why inference must not start now, or an empty string."""
    running = (busy or competing_processes)()
    if running:
        return "competing_processes: " + ", ".join(f"{name}({pid})" for pid, name in running)
    available = memory()["available"]
    if available and available < config.limits.memory_start_mib:
        return f"low_memory: {available} MiB available, {config.limits.memory_start_mib} required"
    return ""


def one_request(server: Server, config: Config) -> dict[str, Any]:
    began = time.monotonic()
    try:
        done = server.complete(
            SYSTEM,
            USER,
            GRAMMAR,
            max_tokens=config.limits.max_tokens,
            deadline=began + config.limits.request_seconds,
        )
        parsed = json.loads(done.content).get("sample") in ("a1", "b2")
    except TimeoutError:
        return {"outcome": "timeout", "ms": (time.monotonic() - began) * 1000}
    except (LocalError, ValueError, AttributeError) as exc:
        code = exc.code if isinstance(exc, LocalError) else "unparseable"
        return {"outcome": code, "ms": (time.monotonic() - began) * 1000}
    return {
        "outcome": "completed" if parsed and not done.truncated else "unparseable",
        "ms": (time.monotonic() - began) * 1000,
        "server_ms": done.server_ms,
        "prompt_tokens": done.prompt_tokens,
        "output_tokens": done.output_tokens,
    }


def smoke(config: Config, binary: Path, model: Path, out: Path) -> dict[str, Any]:
    refusal = host_refusal(config)
    if refusal:
        raise LocalError("host_not_ready", refusal)
    runtime = inspect_runtime(binary, sha256_file)
    model_sha = sha256_file(model)
    out.mkdir(mode=0o700, parents=False, exist_ok=False)
    server = Server(
        runtime,
        model,
        context=config.server.context,
        threads=config.server.threads,
        log=out / "server.log",
        startup_seconds=config.limits.startup_seconds,
    )
    requests: list[dict[str, Any]] = []
    load_ms, failure = None, ""
    with Sampler(config.limits.memory_floor_mib) as sampler:
        try:
            load_ms = server.start()
            sampler.pid = server.pid
            for label in ("first", "warm"):
                result = {"label": label, **one_request(server, config)}
                requests.append(result)
                sampler.sample()
                if result["outcome"] != "completed" or sampler.low.is_set():
                    break
        except LocalError as exc:
            failure = exc.code
        finally:
            shutdown = server.stop()
    usage = sampler.usage.report()
    completed = len(requests) == 2 and all(r["outcome"] == "completed" for r in requests)
    pinned = model_sha == config.model.sha256 and runtime.commit.startswith(config.runtime.commit)
    checks = {
        "completed": completed,
        "latency": completed and requests[1]["ms"] <= config.limits.request_seconds * 1000,
        "memory": not sampler.low.is_set() and usage["peak_rss_mib"] <= config.limits.peak_rss_mib,
        "swap": usage["swap_growth_mib"] <= config.limits.swap_growth_mib,
        "shutdown": shutdown["port_closed"],
    }
    report = {
        "schema": "rp.local.smoke.v1",
        "evidence": "pinned_runtime_and_model" if pinned else "plumbing_only",
        "passed": all(checks.values()),
        "checks": checks,
        "failure": failure,
        "cold_load_ms": load_ms,
        "requests": requests,
        "resources": usage,
        "shutdown": shutdown,
        "runtime": {"version": runtime.version, "commit": runtime.commit, "sha256": runtime.sha256},
        "model": {"name": model.name, "sha256": model_sha},
    }
    write_new(out / "smoke.json", report)
    return report
