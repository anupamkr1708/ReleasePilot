"""Fixed local transport with bounded JSON frames. No dynamic executable, code or endpoint."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal, NoReturn, get_args

from pydantic import Field, model_validator

from ..engine.evidence import decode
from ..engine.permissions import digest
from ..planning.contracts import Strict, ensure
from ..planning.graph import parse
from ..planning.provider import SYSTEM, Reply
from ..semantic.boundary import Permit, request_live
from .scoring import Attempt, Count

Mode = Literal[
    "repair",
    "first",
    "clarify",
    "abstain",
    "missing",
    "outage",
    "quota",
    "slow",
    "crash",
    "stale",
    "large",
    "canary",
]


class Usage(Strict):
    input_tokens: Count
    output_tokens: Count
    reasoning_tokens: Count
    total_tokens: Count

    @model_validator(mode="after")
    def bounded(self) -> Usage:
        if (
            self.total_tokens != self.input_tokens + self.output_tokens
            or self.total_tokens == 0
            or self.output_tokens > 192
            or self.reasoning_tokens > self.output_tokens
        ):
            raise ValueError("usage mismatch")
        return self


class Frame(Strict):
    status: Literal["reply", "quota", "outage"]
    content: str = Field(max_length=1024)
    usage: Usage | None


class Configuration(Strict):
    schema_id: Literal["rp.ipc.1"] = "rp.ipc.1"
    model: Literal["openai/gpt-oss-120b"] = "openai/gpt-oss-120b"
    limit: Literal[192] = 192
    temperature: Literal[0] = 0


def packet(message: str) -> bytes:
    # The historical accounted adviser checks exact canonical text against approved cards first.
    ensure(len(message.encode()) <= 4096, "oversize")
    obj = decode(message.encode())
    ensure(
        set(obj) == {"objective", "alternatives", "schema_correction"}
        and type(obj["schema_correction"]) is bool
        and 2 <= len(obj["alternatives"]) <= 8,
        "bad_projection",
    )
    aliases = set()
    for option in obj["alternatives"]:
        ensure(
            set(option) == {"id", "operation", "attributes"}
            and re.fullmatch(r"c[a-f0-9]{16}", option["id"]) is not None
            and option["id"] not in aliases,
            "bad_projection",
        )
        aliases.add(option["id"])
    cfg = Configuration()
    wire = json.dumps(
        dict(
            schema=cfg.schema_id,
            model=cfg.model,
            temperature=cfg.temperature,
            limit=cfg.limit,
            instructions=SYSTEM,
            message=obj,
        ),
        separators=(",", ":"),
    ).encode()
    ensure(len(wire) <= 6144, "oversize")
    return wire


async def exchange(data: bytes, mode: Mode, deadline: float, authorized: Callable[[], bool]) -> Frame:
    ensure(mode in get_args(Mode) and len(data) <= 6144, "unsafe_transport")
    env = {"SystemRoot": os.environ["SYSTEMROOT"]} if sys.platform == "win32" else {}
    with tempfile.TemporaryDirectory() as folder:
        ensure(time.perf_counter() < deadline, "deadline")
        launch = asyncio.create_task(
            asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                "-S",
                "-B",
                str(Path(__file__).with_name("worker.py").resolve()),
                mode,
                env=env,
                cwd=folder,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=4096,
                close_fds=True,
            )
        )
        try:
            proc = await asyncio.shield(launch)
        except asyncio.CancelledError:
            proc = await launch
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
            await proc.wait()
            raise
        try:
            assert proc.stdin and proc.stdout
            ensure(authorized(), "revoked_before_write")
            if time.perf_counter() >= deadline:
                raise TimeoutError
            async with asyncio.timeout(max(0, deadline - time.perf_counter())):
                proc.stdin.write(data)
                await proc.stdin.drain()
                proc.stdin.close()
                buf = bytearray()
                while part := await proc.stdout.read(4097 - len(buf)):
                    buf.extend(part)
                    ensure(len(buf) <= 4096, "worker_output_limit")
                ensure(await proc.wait() == 0, "worker_exit")
                return Frame.model_validate(decode(bytes(buf)))
        finally:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
                await asyncio.shield(proc.wait())


class Transport:
    def __init__(self, mode: Mode, deadline: float, authorized: Callable[[], bool]):
        self.mode = mode
        self.authorized = authorized
        self.deadline = deadline
        self.events: list[Attempt] = []

    async def __call__(self, message: str) -> Reply:
        ensure(self.authorized() and len(self.events) < 2, "no_authority")
        data = packet(message)
        event = Attempt(outcome="interrupted")
        try:
            frame = await exchange(data, self.mode, self.deadline, self.authorized)
            if time.perf_counter() >= self.deadline:
                raise TimeoutError
            ensure(self.authorized(), "revoked")
            if not frame.usage:
                event = Attempt(outcome="missing_usage")
                return Reply(content=frame.content)
            usage = frame.usage.model_dump()
            if frame.status != "reply":
                event = Attempt(outcome=frame.status, **usage)
                raise RuntimeError("transport refused")
            try:
                choice = parse(frame.content)
            except (ValueError, RecursionError):
                event = Attempt(outcome="malformed", **usage)
            else:
                ids = {x["id"] for x in json.loads(message)["alternatives"]}
                event = Attempt(outcome="valid" if set(choice.ranking) <= ids else "unknown_choice", **usage)
            return Reply(content=frame.content, tokens=frame.usage.total_tokens)
        except TimeoutError:
            event = Attempt(outcome="timeout")
            raise
        finally:
            self.events.append(event)


def groq_projection(message: str, permit: Permit, deadline: float) -> dict[str, Any]:
    """Pure conversion at the pre-transport boundary. No SDK, endpoint or secrets."""
    wire = json.loads(packet(message))
    msg = wire["message"]
    for i, option in enumerate(msg["alternatives"]):
        option["id"] = f"option{i}"
    templates = [
        json.dumps(
            dict(schema_correction=repair, objective=msg["objective"], alternatives=msg["alternatives"]),
            separators=(",", ":"),
        )
        for repair in (False, True)
    ]
    remaining = deadline - time.perf_counter()
    ensure(
        0 < remaining <= 12
        and permit.mode == "live"
        and permit.projection == digest(templates)
        and permit.instructions == digest(SYSTEM)
        and permit.model == wire["model"]
        and permit.output == wire["limit"]
        and permit.retries == 0
        and permit.temperature == 0,
        "provider_policy",
    )
    return dict(
        model=permit.model,
        max_tokens=permit.output,
        temperature=0,
        timeout=remaining,
        max_retries=0,
        response_format={"type": permit.response},
        callbacks=[],
        messages=[("system", wire["instructions"]), ("human", message)],
    )


def groq_frame(raw: Any) -> Frame:
    """Only a fully accounted structured response can be eligible for repair."""
    ensure(
        not getattr(raw, "tool_calls", None)
        and not getattr(raw, "invalid_tool_calls", None)
        and isinstance(raw.content, str),
        "tool_output",
    )
    meta = raw.usage_metadata
    ensure(isinstance(meta, dict) and isinstance(meta.get("output_token_details"), dict), "usage_missing")
    usage = Usage(
        input_tokens=meta.get("input_tokens"),
        output_tokens=meta.get("output_tokens"),
        total_tokens=meta.get("total_tokens"),
        reasoning_tokens=meta["output_token_details"].get("reasoning"),
    )
    Attempt(outcome="valid", simulated=False, **usage.model_dump())
    return Frame(status="reply", content=raw.content, usage=usage)


def locked_policy(permit: Permit, owner_digest: str) -> NoReturn:
    """The existing live gate has no unlock. No SDK client is created here."""
    request_live(permit, owner_digest=owner_digest)
