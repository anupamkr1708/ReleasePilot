"""Fixed Playwright worker. Never forward a browser diagnostic, body or unreviewed field."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..files import ROOT
from .browser import DOCKER_SOCKET, ENV_ALLOWED, chromium_path
from .budget import blocking, remaining
from .errors import EngineError
from .evidence import render
from .hosted import Generation, require
from .spec import HostedBoundary

if TYPE_CHECKING:
    from .journey import Journey


def preflight() -> None:
    """Fail closed on missing or substituted local tooling before the first health GET."""
    require(not (os.name == "posix" and os.access(DOCKER_SOCKET, os.W_OK)), "engine_socket_writable")
    require(bool(shutil.which("node")) and Path(__file__).with_suffix(".cjs").is_file(), "worker_unavailable")
    for name in ("playwright", "playwright-core"):
        metadata = ROOT / "node_modules" / name / "package.json"
        require(
            metadata.is_file()
            and json.loads(metadata.read_bytes()).get("version") == "1.59.0-alpha-1771104257000",
            "playwright_version",
        )
    require(Path(chromium_path()).is_file(), "browser_unavailable")


async def drive(j: Journey, host: Generation, policy: HostedBoundary) -> str | None:
    sc = j.scenario
    assert sc.mutation is not None
    ref = "response:" + sc.responses[0].id
    proc = None
    reason = "exchange_unproven"
    try:
        async with asyncio.timeout(remaining(j.budgets.journey_seconds)):
            require(not (os.name == "posix" and os.access(DOCKER_SOCKET, os.W_OK)), "engine_socket_writable")
            await blocking(j.revalidate, j.grant)
            j.grant.check_time()
            worker = Path(__file__).with_suffix(".cjs")
            plan = dict(
                entry=host.origin + host.entry,
                destination=host.origin + sc.mutation.path,
                executable=await blocking(chromium_path),
                limit=policy.max_bytes,
                timeout=max(1, int(remaining(j.budgets.tool_seconds) * 1000)),
                steps=[
                    dict(
                        action=s.action,
                        role=s.target.role,
                        name=s.target.name,
                        value=render(s.value, j.values) if s.value else "",
                    )
                    for s in sc.steps
                ],
            )
            proc = await asyncio.create_subprocess_exec(
                shutil.which("node") or "node",
                str(worker),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env={k: os.environ[k] for k in ENV_ALLOWED if k in os.environ},
                limit=1024,
            )
            assert proc.stdin and proc.stdout
            proc.stdin.write(json.dumps(plan).encode() + b"\n")
            await proc.stdin.drain()
            require(await proc.stdout.readline() == b"ready\n", "browser_not_ready")
            j.dispatch_started = time.monotonic()
            await blocking(j.claim, j.baseline)
            await blocking(j.revalidate, j.grant)
            remaining(1)
            host.arm(j.run_id, j.grant)
            j.writes_dispatched = 1
            j.trace.add("write_dispatch", step=j.grant.step)
            proc.stdin.write(b"dispatch\n")
            await proc.stdin.drain()
            line = await proc.stdout.readline()
            while line in (
                b"phase:pair\n",
                b"phase:request\n",
                b"phase:response\n",
                b"phase:closing\n",
                b"phase:context_closed\n",
            ):
                j.trace.add("worker_phase", stage=line.decode().strip())
                line = await proc.stdout.readline()
            if line in (
                b"dispatch\n",
                b"pair\n",
                b"request\n",
                b"response\n",
                b"completion\n",
                b"identity\n",
                b"status\n",
            ):
                j.trace.add("worker_failure", stage=line.decode().strip())
            proc.stdin.close()
            require(await proc.wait() == 0 and bool(line), "exchange_unproven")
            wire: dict[str, Any] = json.loads(line)
            exchange = str(uuid.UUID(wire["exchange"]))
            require(exchange not in (j.grant.key, j.grant.operation_id))
            await blocking(j.revalidate, j.grant)
            j.exchange_digest = host.corroborate(wire)
            j.dispatch_lower_bound = j.dispatch_started
            j.evidence[ref] = j.context(j.grant.key).record(
                ref,
                "playwright",
                "browser_network",
                "observed",
                payload={"status": wire["status"], "count": 1},
                provenance={"exchange": exchange, "method": "POST", "source": "paired_playwright"},
            )
            j.trace.add("exchange_confirmed", exchange=exchange)
            return None
    except EngineError as exc:
        reason = exc.code
    except (TimeoutError, OSError, ValueError, KeyError, TypeError, asyncio.IncompleteReadError):
        reason = "exchange_unproven"
    finally:
        host.disarm()
        if proc and proc.stdin:
            proc.stdin.close()
        if proc and proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), 2)
            except TimeoutError:
                proc.kill()
                await asyncio.wait_for(proc.wait(), 2)
    j.write_uncertain = bool(j.writes_dispatched)
    j.trace.add("exchange_unavailable", reason=reason)
    j.evidence[ref] = j.context(j.grant.key).record(
        ref, "playwright", "browser_network", "unavailable", detail=reason
    )
    return reason
