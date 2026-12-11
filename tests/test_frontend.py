"""Frontend -> HTTP -> FastAPI -> SQLite, with the real app.js under Node and a real uvicorn server."""
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import pytest
import httpx
from releasepilot.core import ROOT
from .helpers import count_quotes

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is required by the project")


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    db = tmp_path_factory.mktemp("fe") / "q.sqlite"
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {**os.environ, "QUOTE_DB": str(db)}
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app:app", "--app-dir", str(ROOT / "target-app/backend"), "--port", str(port), "--log-level", "warning"],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(base + "/api/health", timeout=0.5).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    yield base, db
    proc.terminate()
    proc.wait(timeout=5)


def page(server, search, steps):
    base, _ = server
    out = subprocess.run(
        ["node", str(ROOT / "tests/js/harness.mjs"), str(ROOT / "target-app/frontend"), base, json.dumps({"search": search, "steps": steps})],
        capture_output=True, text=True, check=True, timeout=30,
    )
    return json.loads(out.stdout)


KEY = "rp_" + "f" * 20


def test_runner_key_travels_frontend_to_sqlite_and_repeated_clicks_are_one_quote(server):
    out = page(server, f"?ui=desk&rid={KEY}", [{"set": "member"}, {"click": "final"}, {"click": "final"}])
    posts = [r for r in out["requests"] if r["method"] == "POST"]
    assert [p["key"] for p in posts] == [KEY, KEY] and [p["status"] for p in posts] == [200, 200]
    assert out["clicks"][0] == out["clicks"][1] and out["clicks"][0].startswith("Quote ")
    quote = httpx.get(server[0] + "/api/requests/" + KEY).json()
    assert quote["presentations"] == 2 and quote["quote"]["id"] in out["clicks"][0]
    assert count_quotes(server[1]) >= 1  # shared module-scoped db; this key owns exactly one row


def test_preview_is_a_get_with_no_key_and_creates_nothing(server):
    before = count_quotes(server[1])
    out = page(server, "?ui=desk&rid=" + "rp_" + "p" * 20, [{"set": "member"}, {"click": "preview", "name": "Preview estimate"}])
    assert [(r["method"], r["url"], r["key"]) for r in out["requests"]] == [("GET", "/api/estimate?customer=member", None)]
    assert out["clicks"][-1] == "Estimate | member | INR 100 | HTTP 200"  # seeded display constant
    assert count_quotes(server[1]) == before


def test_self_minted_key_is_new_per_request_and_kept_across_unknown_outcomes(server):
    out = page(server, "", [
        {"set": "standard"}, {"click": "final"},                # settled 200 -> next request gets a new key
        {"click": "final"},
        {"set": "member", "failNext": 1}, {"click": "final"},   # network error: outcome unknown
        {"click": "final"},                                     # retry, same customer: same key
        {"set": "standard", "failNext": 1}, {"click": "final"},  # unknown again
        {"set": "member"}, {"click": "final"},                  # different customer: different logical request
    ])
    keys = [r["key"] for r in out["requests"] if r["method"] == "POST"]
    assert len(keys) == 6 and all(len(k) == 32 for k in keys)
    assert keys[0] != keys[1]            # two separate quote requests
    assert keys[2] == keys[3]            # unknown outcome then retry reuses the key
    assert keys[4] != keys[5] and keys[4] != keys[3]  # customer change is a new logical request
    assert out["clicks"][2] == "Request outcome unknown" and out["clicks"][3].startswith("Quote ")


def test_invalid_runner_key_is_ignored_and_unknown_variant_is_not_the_default_page(server):
    out = page(server, "?rid=bad", [{"set": "standard"}, {"click": "final"}])
    assert out["requests"][0]["key"] not in (None, "bad")
    out = page(server, "?ui=not-a-variant", [])
    assert out["layout"]["hidden"] is True and out["layout"]["result"] == "Unsupported page variant"


@pytest.mark.parametrize(
    "ui,buttons,label",
    [("", ["Request quote"], None), ("wording", ["Calculate price"], "Account category"),
     ("desk", ["Preview estimate", "Request final quote"], "Customer type"),
     ("desk-reorder", ["Request final quote", "Preview estimate"], "Customer type"),
     ("desk-plain", ["Lock in this price", "Just show me the price"], "Account type"),
     ("desk-ambiguous", ["Continue", "Next"], "Customer type")],
)
def test_variants_render_the_documented_controls(server, ui, buttons, label):
    out = page(server, f"?ui={ui}" if ui else "", [])
    assert out["layout"]["buttons"] == buttons
    if label:
        assert out["layout"]["label"] == label
    assert (out["layout"]["note"] is not None) == (ui == "desk-plain")


def test_same_key_different_customer_is_a_409_shown_as_a_failure(server):
    k = "rp_" + "c" * 20
    page(server, f"?rid={k}", [{"set": "standard"}, {"click": "final"}])
    out = page(server, f"?rid={k}", [{"set": "member"}, {"click": "final"}])
    assert out["clicks"][-1] == "Request failed | member | HTTP 409"
