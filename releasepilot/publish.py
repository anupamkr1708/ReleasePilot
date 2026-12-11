"""Explicit publication. Ambiguous creates require read-only reconciliation."""
import asyncio
import hashlib
import json
import os
import re
import shutil
from filelock import FileLock
from langchain_mcp_adapters.client import MultiServerMCPClient
from .core import folder, save


async def github_tool(name, args):
    client = MultiServerMCPClient(
        {
            "github": {
                "transport": "stdio",
                "command": shutil.which("github-mcp-server") or "github-mcp-server",
                "args": ["stdio", "--toolsets", "issues"],
                "env": {
                    "GITHUB_PERSONAL_ACCESS_TOKEN": os.environ[
                        "GITHUB_PERSONAL_ACCESS_TOKEN"
                    ]
                },
            }
        }
    )
    async with asyncio.timeout(25):
        async with client.session("github") as session:
            ts = {t.name: t for t in (await session.list_tools()).tools}
            if not set(args) <= set(ts[name].inputSchema["properties"]):
                raise ValueError("GitHub schema mismatch")
            r = await session.call_tool(name, args)
            if r.isError:
                raise ValueError("GitHub MCP error")
            return json.loads(r.content[0].text)


async def publish(run, repo, call=github_tool, *, simulation=False):
    if simulation and (call is github_tool or repo != "fixture/demo"):
        raise ValueError("Simulation requires an injected local publisher")
    if (
        not repo
        or (not simulation and os.getenv("RP_GITHUB_REPO") != repo)
        or not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo)
    ):
        raise ValueError("Repo must match configured demo repository")
    path = folder(run)
    with FileLock(str(path / "publication.lock"), timeout=3):
        doc = json.loads((path / "report.json").read_text())
        i = doc.get("incident")
        if not i or doc["origin"] != ("fixture_replay" if simulation else "live"):
            raise ValueError("Only durable live incidents may be published")
        pub = path / "publication.json"
        old = json.loads(pub.read_text()) if pub.exists() else {}
        fingerprint = hashlib.sha256(
            json.dumps(
                [
                    repo,
                    i["scenario"],
                    i["contract_version"],
                    i["target_release"],
                    i["classification"],
                ]
            ).encode()
        ).hexdigest()[:24]
        marker = "RP-" + fingerprint
        if old and old["repo"] != repo:
            raise ValueError("Publication already bound to another repository")
        if old.get("status") == "published":
            return old
        result = {
            "repo": repo,
            "fingerprint": marker,
            "status": "unconfirmed",
            "attempted": old.get("attempted", False),
            "publisher": "mocked" if simulation else "github_mcp",
        }
        try:
            obj = await call(
                "search_issues",
                {"query": f'repo:{repo} is:issue "{marker}" in:title', "perPage": 10},
            )
            items = obj["items"]
            matches = [
                x
                for x in items
                if marker in x.get("title", "") and isinstance(x.get("number"), int)
            ]
            if matches:
                result.update(status="published", number=matches[0]["number"])
            elif not result["attempted"]:
                result["attempted"] = True
                save(pub, result)
                owner, name = repo.split("/")
                o = i["observed"]
                body = (
                    f"Run {run}. Target {i['target_release']}. Contract {i['contract_version']}.\n"
                    f"Open the local quote desk, select {i['scenario']} and request a quote.\n"
                    f"Expected INR {i['expected_inr']}; displayed {o['displayed']}; correlated API {(o['api'] or {}).get('amount')}; HTTP {o['network_status']}.\n"
                    f"Evidence: {', '.join(i['evidence_ids'])}."
                )
                created = await call(
                    "issue_write",
                    {
                        "owner": owner,
                        "repo": name,
                        "method": "create",
                        "title": f"[{marker}] {i['classification']} in {i['scenario']} quote",
                        "body": body,
                    },
                )
                url = created.get("url") or created.get("html_url") or ""
                match = re.fullmatch(
                    r"https://(?:api\.github\.com/repos/|github\.com/)"
                    + re.escape(repo)
                    + r"/issues/([1-9]\d*)",
                    url,
                )
                if match:
                    result.update(status="published", number=int(match[1]))
        except Exception as exc:
            result["error_type"] = type(exc).__name__
        save(pub, result)
        doc["publication"] = result
        save(path / "report.json", doc)
        return result
