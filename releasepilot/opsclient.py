import asyncio
import json
import httpx
from langchain_mcp_adapters.client import MultiServerMCPClient
from .core import L, T, digest


async def served_display():
    try:
        async with httpx.AsyncClient(timeout=2, trust_env=False) as c:
            r = await c.get(T["origin"] + "/price.js")
            r.raise_for_status()
            if len(r.content) <= 4096:
                return {"sha256": digest(r.text.replace("\r\n", "\n"))}
    except Exception:
        pass
    return {"unavailable": True}


async def rpc(name, args=None):
    async with asyncio.timeout(L["tool_seconds"] + 3):
        client = MultiServerMCPClient(
            {"ops": {"transport": "streamable_http", "url": T["devops"]}}
        )
        async with client.session("ops") as session:
            tools = {t.name: t for t in (await session.list_tools()).tools}
            if name not in tools:
                raise ValueError("Missing DevOps tool")
            res = await session.call_tool(name, args or {})
            if res.isError:
                raise ValueError("DevOps tool failed")
            value = res.structuredContent
            if value is None:
                value = json.loads(res.content[0].text)
            return value


async def health():
    try:
        async with httpx.AsyncClient(timeout=2, trust_env=False) as c:
            r = await c.get(T["origin"] + "/api/health")
            return {
                "status": r.status_code,
                "ready": r.status_code == 200 and r.json() == {"ready": True},
            }
    except Exception:
        return {"status": None, "ready": False}


async def readiness():
    try:
        async with asyncio.timeout(L["readiness_seconds"]):
            while not (await health())["ready"]:
                await asyncio.sleep(0.5)
        return True
    except TimeoutError:
        return False
