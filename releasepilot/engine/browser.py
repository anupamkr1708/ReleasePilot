"""Browser adapter boundary and the Playwright MCP implementation.

The engine sees only this protocol: navigate, observe, three interactions and the
request log. No script evaluation, file, tab or shell capability is exposed.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import AsyncIterator
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from ..files import ROOT
from .budget import blocking, cleanup_seconds, phase, remaining
from .errors import EngineError
from .netpolicy import Pinned, resolver_rules
from .snapshot import Page, parse

REQUIRED_TOOLS = {
    "browser_navigate": {"url"},
    "browser_snapshot": set(),
    "browser_click": {"ref"},
    "browser_select_option": {"ref", "values"},
    "browser_type": {"ref", "text"},
    "browser_network_requests": {"includeStatic"},
}
REQUEST = re.compile(r"^\[([A-Z]+)\] (\S+)(?: => \[([1-5][0-9]{2})\](?=\s|$))?", re.M)


@dataclass(frozen=True)
class Request:
    method: str
    url: str
    status: int | None


class Session(Protocol):
    async def navigate(self, url: str) -> None: ...
    async def observe(self) -> Page: ...
    async def click(self, ref: str) -> None: ...
    async def select(self, ref: str, value: str) -> None: ...
    async def fill(self, ref: str, text: str) -> None: ...
    async def requests(self) -> list[Request]: ...


class Browser(Protocol):
    def open(self, pins: list[Pinned], tool_seconds: float) -> Any:
        """An async context manager yielding an isolated Session."""


# The only variables the browser process inherits. Keep equal to releasepilot.browser.
ENV_ALLOWED = ("PATH", "HOME", "USERPROFILE", "SystemRoot", "TEMP", "TMP", "LOCALAPPDATA", "XDG_RUNTIME_DIR")
DOCKER_SOCKET = "/var/run/docker.sock"


def chromium_path() -> str:
    configured = os.getenv("RP_CHROMIUM")
    if configured:
        return configured
    node = shutil.which("node")
    if not node:
        raise EngineError("browser_unavailable", "node is not installed")
    return subprocess.check_output(
        [node, "-p", "require('playwright').chromium.executablePath()"],
        cwd=ROOT,
        text=True,
        timeout=remaining(5),
    ).strip()


def launch_config(directory: str, pins: list[Pinned]) -> dict[str, Any]:
    """stdio MCP server settings: isolated profile, reduced environment, pinned egress."""
    if os.name == "posix" and os.access(DOCKER_SOCKET, os.W_OK):
        raise EngineError("engine_socket_writable", "drop Docker group access before browsing")
    launch = Path(directory) / "launch.json"
    rules = "--host-resolver-rules=" + resolver_rules(pins)
    launch.write_text(json.dumps({"browser": {"launchOptions": {"args": [rules]}}}))
    return {
        "transport": "stdio",
        "command": shutil.which("node") or "node",
        "args": [
            str(ROOT / "node_modules/@playwright/mcp/cli.js"),
            "--config",
            str(launch),
            "--headless",
            "--isolated",
            "--block-service-workers",
            "--allowed-origins",
            ";".join(str(p.origin) for p in pins),
            "--codegen",
            "none",
            "--snapshot-mode",
            "full",
            "--output-dir",
            directory,
            "--executable-path",
            chromium_path(),
        ],
        "cwd": directory,
        "env": {k: os.environ[k] for k in ENV_ALLOWED if k in os.environ},
    }


class McpSession:
    def __init__(self, raw: Any, tool_seconds: float) -> None:
        self.raw, self.tool_seconds = raw, tool_seconds

    async def _call(self, name: str, args: dict[str, Any]) -> str:
        async with asyncio.timeout(remaining(self.tool_seconds)):
            result = await self.raw.call_tool(name, args)
        if result.isError:
            raise EngineError("browser_tool_error", name)  # never the raw diagnostic
        return "\n".join(b.text for b in result.content if b.type == "text")

    async def navigate(self, url: str) -> None:
        await self._call("browser_navigate", {"url": url})

    async def observe(self) -> Page:
        return parse(await self._call("browser_snapshot", {}))

    async def click(self, ref: str) -> None:
        await self._call("browser_click", {"ref": ref})

    async def select(self, ref: str, value: str) -> None:
        await self._call("browser_select_option", {"ref": ref, "values": [value]})

    async def fill(self, ref: str, text: str) -> None:
        await self._call("browser_type", {"ref": ref, "text": text})

    async def requests(self) -> list[Request]:
        text = await self._call("browser_network_requests", {"includeStatic": True})
        return [Request(m, u, int(s) if s else None) for m, u, s in REQUEST.findall(text)]


class PlaywrightBrowser:
    """One headless, isolated Chromium per journey, with egress pinned to the profile."""

    @asynccontextmanager
    async def open(self, pins: list[Pinned], tool_seconds: float = 12) -> AsyncIterator[Session]:
        from langchain_mcp_adapters.client import MultiServerMCPClient

        with ExitStack() as measurements, tempfile.TemporaryDirectory() as directory:
            with phase("browser_config"):
                config: Any = await blocking(launch_config, directory, pins)
            # MCP uses task-local cancel scopes. Always close it on the entering task.
            async with asyncio.timeout(remaining(900)) as lifecycle:
                async with MultiServerMCPClient({"browser": config}).session("browser") as raw:
                    try:
                        schemas = {
                            t.name: set(t.inputSchema.get("properties", {}))
                            for t in (await raw.list_tools()).tools
                        }
                        if any(n not in schemas or not k <= schemas[n] for n, k in REQUIRED_TOOLS.items()):
                            raise EngineError("mcp_schema_changed", "browser tool schema differs")
                        yield McpSession(raw, tool_seconds)
                    finally:
                        measurements.enter_context(phase("browser_teardown"))
                        if not lifecycle.expired():
                            lifecycle.reschedule(asyncio.get_running_loop().time() + cleanup_seconds())
