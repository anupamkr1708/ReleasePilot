import importlib.util
from fastapi.testclient import TestClient
from releasepilot.core import ROOT


def test_target_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("QUOTE_DB", str(tmp_path / "db"))
    spec = importlib.util.spec_from_file_location(
        "quote_target", ROOT / "target-app/backend/app.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    with TestClient(mod.app) as c:
        assert c.get("/api/health").json() == {"ready": True}
        for tier, amount in [("standard", 100), ("member", 90)]:
            r = c.post("/api/quotes", json={"customer": tier})
            assert r.status_code == 200 and r.json()["amount"] == amount
            assert c.get("/api/quotes/" + r.json()["id"]).json() == r.json()
        assert c.post("/api/quotes", json={"customer": "other"}).status_code == 422
