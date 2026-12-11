import json
import pytest
from releasepilot import devops


def test_labels_checked_after_lookup(monkeypatch):
    cid = "a" * 64

    def docker(*args):
        if args[0] == "ps":
            return cid
        return json.dumps(
            [
                {
                    "Id": cid,
                    "Config": {
                        "Labels": {
                            **devops.LABELS,
                            "com.docker.compose.service": "other",
                        }
                    },
                }
            ]
        )

    monkeypatch.setattr(devops, "docker", docker)
    with pytest.raises(ValueError, match="labels"):
        devops.inspect()


def test_fastmcp_readonly_tools_over_real_stdio():
    import asyncio, sys
    from langchain_mcp_adapters.client import MultiServerMCPClient

    async def check():
        code = "from releasepilot.devops import server;server.run(transport='stdio')"
        async with MultiServerMCPClient(
            {
                "ops": {
                    "transport": "stdio",
                    "command": sys.executable,
                    "args": ["-c", code],
                }
            }
        ).session("ops") as s:
            assert {t.name for t in (await s.list_tools()).tools} == {
                "read_display_source",
                "start_approved_target_service",
                "inspect_target_service",
                "get_target_logs",
            }
            r = await s.call_tool("read_display_source", {})
            assert not r.isError
            obj = r.structuredContent or json.loads(r.content[0].text)
            assert obj["path"] == "target-app/frontend/price.js"

    asyncio.run(check())
