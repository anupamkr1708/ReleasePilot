import asyncio
import json
from releasepilot.core import folder, home
from releasepilot.publish import publish
from releasepilot.workflow import new


def test_timed_out_create_is_reconciled_without_second_write(monkeypatch):
    secret = "token-canary-987654"
    monkeypatch.setenv("GITHUB_PERSONAL_ACCESS_TOKEN", secret)
    d = asyncio.run(new("member", case="bug"))
    assert d["publication"]["status"] == "disabled"
    writes = []

    async def uncertain(name, args):
        if name == "search_issues":
            return {"items": []}
        writes.append(args["title"])
        raise TimeoutError(secret)

    for _ in range(2):
        assert (
            asyncio.run(publish(d["run"], "fixture/demo", uncertain, simulation=True))[
                "status"
            ]
            == "unconfirmed"
        )
    assert len(writes) == 1

    async def reconciled(name, args):
        assert name == "search_issues"
        return {"items": [{"number": 41, "title": writes[0]}]}

    p = asyncio.run(publish(d["run"], "fixture/demo", reconciled, simulation=True))
    assert p["status"] == "published" and p["number"] == 41
    doc = json.loads((folder(d["run"]) / "report.json").read_text())
    assert doc["incident"]["classification"] == "functional_regression"
    assert all(
        secret.encode() not in f.read_bytes() for f in home().rglob("*") if f.is_file()
    )
