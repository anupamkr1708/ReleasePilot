"""Real local applications. No discovery endpoint, receipt endpoint, or instance header."""

import asyncio
import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, Response

from releasepilot.engine.errors import ConfigError, Refused
from releasepilot.engine.hosted import document, host, length
from releasepilot.engine.service import Service
from releasepilot.engine.spec import load

from .engine_support import run

BROWSER = pytest.mark.skipif(os.getenv("RP_REQUIRE_BROWSER") != "1", reason="requires pinned Chromium worker")
POLICY = dict(
    version="2",
    mode="operator_asgi",
    media="application/json",
    max_bytes=512,
    storage_source="ledger",
    business_key="ticket",
    accepted_ms="received",
)


def archive(root: Path, fault):
    """Accession a print by catalog number."""
    db = root / "records.sqlite"
    app = FastAPI(openapi_url=None)
    with closing(sqlite3.connect(db)) as con:
        con.execute(
            "CREATE TABLE prints (token TEXT PRIMARY KEY,ticket TEXT UNIQUE,edition INTEGER,"
            "state TEXT,received INTEGER)"
        )

    @app.get("/")
    async def index():
        payload = (
            "{token:new URLSearchParams(location.search).get('ref'),"
            "ticket:document.querySelector('input').value,edition:4}"
        )
        code = (
            "fetch('/accessions',{method:'POST',headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify(" + payload + ")}).then(r=>r.text())"
        )
        if fault == "extra":
            code += ";" + code
        if fault == "wrong":
            code = code.replace("edition:4", "edition:5")
        if fault == "query":
            code = code.replace("/accessions", "/accessions?other=1")
        if fault == "media":
            code = code.replace("application/json", "text/plain")
        return HTMLResponse('<input aria-label="Catalog"><button onclick="' + code + '">File print</button>')

    @app.post("/accessions")
    async def accession(request: Request):
        data = await request.json()
        tick = time.time_ns() // 1000000
        with closing(sqlite3.connect(db)) as con:
            con.execute(
                "INSERT INTO prints VALUES (:token,:ticket,:edition,'filed',:received)",
                dict(data, received=tick),
            )
            con.commit()
        if fault == "lost":
            return Response(status_code=503)
        if fault == "redirect":
            return Response(status_code=307, headers={"Location": "/accessions"})
        if fault == "invalid":
            return Response(b'{"token":"bad","token":4}', media_type="application/json")
        if fault == "pause":
            await asyncio.sleep(0.8)
        return dict(data, state="filed", received=tick + (fault == "conflict"))

    @app.get("/ready")
    async def ready():
        return {"ready": True}

    return app


def training(root: Path, fault):
    """Register one student in a class and read the independently counted attendance log."""
    db = root / "records.sqlite"
    app = FastAPI(openapi_url=None)
    polls = 0
    with closing(sqlite3.connect(db)) as con:
        con.execute(
            "CREATE TABLE places (token TEXT PRIMARY KEY,ticket TEXT UNIQUE,course TEXT,"
            "state TEXT,received INTEGER)"
        )
        con.execute("CREATE TABLE entries (ticket TEXT,token TEXT,at_ms INTEGER)")

    @app.get("/")
    async def index():
        return HTMLResponse("""<select aria-label="Course"><option value="math">Math</option>
        <option value="art">Art</option></select><button>Enroll</button>
        <script>document.querySelector('button').onclick=()=>fetch('/places',{method:'POST',
        headers:{'Content-Type':'application/json'},body:JSON.stringify({ticket:'S-9',
        token:new URLSearchParams(location.search).get('ref'),
        course:document.querySelector('select').value})})
        .then(r=>r.text())
        </script>""")

    @app.get("/ready")
    async def ready():
        return {"ready": True}

    @app.post("/places", status_code=201)
    async def enroll(request: Request):
        data = await request.json()
        tick = time.time_ns() // 1000000
        with closing(sqlite3.connect(db)) as con:
            con.execute(
                "INSERT INTO places VALUES (:token,:ticket,:course,'enrolled',:received)",
                dict(data, received=tick),
            )
            for _ in range(2 if fault == "duplicate" else 1):
                con.execute(
                    "INSERT INTO entries VALUES (?,?,?)",
                    (data["ticket"], data["token"], tick - (fault == "early")),
                )
            con.commit()
        return dict(data, state="enrolled", received=tick)

    @app.get("/attendance/{ticket}")
    async def attendance(ticket: str):
        nonlocal polls
        polls += 1
        if polls == 1:
            return Response('{"phase":"indexing"}', 202, media_type="application/json")
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as con:
            rows = con.execute("SELECT token, at_ms FROM entries WHERE ticket=?", (ticket,)).fetchall()
        return dict(
            ticket=ticket,
            token="stale" if fault == "stale" else rows[0][0],
            recorded=rows[0][1],
            count=len(rows),
        )

    return app


@contextmanager
def setup(tmp_path, application=archive, fault=""):
    workspace = tmp_path / "data"
    with host(lambda root: application(root, fault), workspace, "records.sqlite") as g:
        school = application is training
        path = tmp_path / "profile.json"
        route, table, state, key, val = (
            ("/places", "places", "enrolled", "course", "art")
            if school
            else ("/accessions", "prints", "filed", "edition", 4)
        )
        fields = {
            "/ticket": "string",
            "/token": "string",
            "/" + key: "string" if school else "integer",
            "/state": "string",
            "/received": "integer",
        }
        sources = [
            dict(
                id="ledger",
                adapter="sqlite",
                database="records.sqlite",
                table=table,
                key_column="token",
                key="{correlation_id}",
                columns=[f[1:] for f in fields],
                fields=fields,
                identity={"/ticket": "payload.ticket", "/token": "key"},
            )
        ]
        checks = [
            dict(
                id="status",
                op="equals",
                evidence="response:write",
                pointer="/status",
                expected=201 if school else 200,
            ),
            dict(id="once", op="equals", evidence="response:write", pointer="/count", expected=1),
            dict(id="state", op="equals", evidence="ledger", pointer="/state", expected=state),
        ]
        if school:
            sources.append(
                dict(
                    id="events",
                    adapter="rest",
                    path="/attendance/{input.ticket}",
                    identity={"/ticket": "payload.ticket", "/token": "payload.token"},
                    fields={
                        "/ticket": "string",
                        "/token": "string",
                        "/recorded": "integer",
                        "/count": "integer",
                    },
                    visibility=dict(
                        anchor="dispatch_lower_bound",
                        reads=2,
                        seconds=12,
                        delay=0.02,
                        pending_when=[dict(status=202, pointer="/phase", equals="indexing")],
                    ),
                )
            )
            checks.extend(
                [
                    dict(id="total", op="equals", evidence="events", pointer="/count", expected=1),
                    dict(
                        id="order",
                        op="gte",
                        evidence="events",
                        pointer="/recorded",
                        expected_from=dict(evidence="ledger", pointer="/received"),
                    ),
                ]
            )
        profile = dict(
            schema_version="3",
            write_boundary=POLICY,
            workspace_env="SYNTH",
            budgets=dict(journey_seconds=22),
            target=dict(
                id=table,
                name=table,
                instance=g.identity,
                environment="local",
                allowed_effects=["read_only", "test_write"],
            ),
            connection=dict(base_url=g.origin, allowed_origins=[g.origin]),
            evidence_sources=sources,
            health=dict(path="/ready", pointer="/ready", equals=True, seconds=2),
            scenario_contracts=[dict(id="register", file="case.json")],
        )
        identity = {"ticket": "{input.ticket}", key: val}
        sc = dict(
            schema_version="3",
            id="register",
            version="1",
            objective="Submit one registration",
            inputs={"ticket": "S-9" if school else "P-74"},
            entry="/",
            navigation_effect="read_only",
            correlation=dict(query_param="ref"),
            preconditions=[dict(id="unused", op="absent", evidence="before:ledger")],
            steps=[
                dict(
                    action="select" if school else "fill",
                    effect="read_only",
                    target=dict(
                        role="combobox" if school else "textbox", name="Course" if school else "Catalog"
                    ),
                    value="art" if school else "{input.ticket}",
                ),
                dict(
                    action="click",
                    effect="test_write",
                    target=dict(role="button", name="Enroll" if school else "File print"),
                ),
            ],
            mutation=dict(
                path=route,
                payload=dict(identity, token="{correlation_id}"),
                identity_fields={n: n for n in identity},
                proof=dict(
                    database="records.sqlite",
                    table=table,
                    key="token",
                    identity=identity,
                    invariants={"state": state},
                ),
            ),
            responses=[dict(id="write", method="POST", path=route)],
            assertions=checks,
        )
        path.write_text(json.dumps(profile))
        (tmp_path / "case.json").write_text(json.dumps(sc))
        service = Service(tmp_path / "state", environ={"SYNTH": str(workspace)})
        yield g, path, service


def approve(g, path, s, ttl=60):
    return g.authorize(s.store, path, "register", review=load(path).sha256, ttl=ttl)


def perform(g, path, s, gid):
    return s.verify(path, "register", grant_id=gid, generation=g)


def rows(tmp, table):
    db = tmp / "data/records.sqlite"
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as con:
        return con.execute("SELECT * FROM " + table).fetchall()


@BROWSER
@pytest.mark.parametrize(
    ("app", "fault", "verdict"),
    [
        (archive, "", "pass"),
        (training, "", "pass"),
        (archive, "lost", "inconclusive"),
        (archive, "conflict", "inconclusive"),
        (archive, "extra", "inconclusive"),
        (archive, "wrong", "inconclusive"),
        (archive, "media", "inconclusive"),
        (archive, "redirect", "inconclusive"),
        (archive, "invalid", "inconclusive"),
        (training, "stale", "inconclusive"),
        (training, "early", "functional_regression"),
        (training, "duplicate", "functional_regression"),
    ],
)
def test_browser(tmp_path, app, fault, verdict):
    with setup(tmp_path, app, fault) as (g, p, s):
        gid = approve(g, p, s)
        report = run(perform(g, p, s, gid))
        if report["verdict"] != verdict:
            print(g.reads, g.attempts, g.admitted, g.projection is not None, report["timeline"])
        assert report["verdict"] == verdict, (report["reason_code"], report["timeline"])
        physical = "prints" if app is archive else "places"
        before = rows(tmp_path, physical)
        assert report["writes_dispatched"] == 1
        assert len(before) == g.admitted
        if fault == "extra":
            assert g.admitted <= 1
        else:
            assert g.attempts == 1 and g.admitted == int(fault not in ("wrong", "media"))
        if app is training:
            assert len(rows(tmp_path, "entries")) == (2 if fault == "duplicate" else 1)
        if not fault:
            proof = next(e for e in report["evidence"] if e["ref"] == "response:write")
            assert proof["provenance"]["source"] == "paired_playwright"
            assert (
                len({proof["provenance"]["exchange"], report["operation_id"], before[0][0], before[0][1]})
                == 4
            )
            assert before[0][0] == report["correlation_id"]
            assert g.reads == (4 if app is training else 2)
            assert before[0][1] not in json.dumps(report)
            assert (
                "exchange_digest"
                not in (s.store.directory / "engine-runs" / report["run_id"] / "report.json").read_text()
            )
        if fault == "conflict":
            assert report["reason_code"] == "exchange_storage_conflict"
        if fault in ("lost", "wrong", "extra", "media", "redirect", "invalid"):
            assert report["write_uncertain"]
        print(
            json.dumps(
                dict(
                    application=app.__name__,
                    fault=fault,
                    verdict=verdict,
                    attempts=g.attempts,
                    admitted=g.admitted,
                    reads=g.reads,
                    rows=len(before),
                    duration_s=report["duration_s"],
                    private_bytes=len(json.dumps(report).encode()),
                )
            )
        )
        restarted = Service(s.store.directory, environ=s.environ)
        for _ in range(2):
            later = restarted.reconcile_business(report["run_id"])
            assert later["historical_verdict"] == verdict and later["recovery"] is None
            proof = later["original_verification"]
            assert proof["writes_dispatched"] == 0
            assert (proof["verdict"] == "pass") == (verdict == "pass")
        with pytest.raises(Refused):
            run(perform(g, p, s, gid))
        assert rows(tmp_path, physical) == before


@BROWSER
@pytest.mark.parametrize("fault", ["cancel", "finish", "competition", "query"])
def test_interruption(tmp_path, monkeypatch, fault):
    with setup(tmp_path, archive, "pause" if fault == "cancel" else fault) as (g, p, s):
        gid = approve(g, p, s)

        async def race():
            return await asyncio.gather(perform(g, p, s, gid), perform(g, p, s, gid), return_exceptions=True)

        async def cancel():
            task = asyncio.create_task(perform(g, p, s, gid))
            async with asyncio.timeout(20):
                while not rows(tmp_path, "prints"):
                    assert not task.done()
                    await asyncio.sleep(0.01)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

        if fault == "competition":
            results = run(race())
            assert sum(isinstance(x, Refused) for x in results) == 1
            assert [x["verdict"] for x in results if isinstance(x, dict)] == ["pass"]
        elif fault == "query":
            assert run(perform(g, p, s, gid))["verdict"] == "inconclusive"
            assert g.attempts == g.admitted == 0 and not rows(tmp_path, "prints")
            return
        else:
            if fault == "finish":

                def fail(*args):
                    raise sqlite3.OperationalError("synthetic receipt failure")

                monkeypatch.setattr(s.store, "finish", fail)
                with pytest.raises(sqlite3.OperationalError):
                    run(perform(g, p, s, gid))
            else:
                run(cancel())
            restarted = Service(s.store.directory, environ=s.environ)
            [rid] = restarted.store.pending()
            for _ in range(2):
                result = restarted.reconcile_business(rid)
                assert result["recovery"] is None
                assert result["original_verification"]["writes_dispatched"] == 0
                assert result["original_verification"]["verdict"] == "inconclusive"
            with pytest.raises(Refused):
                run(perform(g, p, s, gid))
        assert g.attempts == g.admitted == len(rows(tmp_path, "prints")) == 1
        print(fault, "attempts", g.attempts, "admitted", g.admitted)


@pytest.mark.parametrize(
    "body",
    [
        b"{}",
        b'{"a":true}',
        b'{"a":1.0}',
        b'{"a":1,"b":1}',
        b'{"a":1,"a":1}',
        b'{"a":1,"\\u0061":1}',
        b'{"a":Infinity}',
        b'{"a":NaN}',
        b'{"a":1e999}',
        b'{"a":1',
        b"\xff",
        b'{"a":1}' + b" " * 64,
        '{"a":1}'.encode("utf-16"),
        b'\xef\xbb\xbf{"a":1}',
    ],
)
def test_malformed(body):
    with pytest.raises(ValueError):
        document(body, 64, {"a": 1})


@pytest.mark.parametrize("tick", [True, 0, -1, 2**53, 4.0, "5", None])
def test_time_type(tick):
    with pytest.raises(ValueError):
        document(json.dumps(dict(a=1, at=tick)).encode(), 64, {"a": 1}, "at")
    assert document(b'{"a":1,"at":1}', 64, {"a": 1}, "at")["at"] == 1


@pytest.mark.parametrize(
    "bad",
    [
        [],
        [(b"content-length", b"65")],
        [(b"content-length", b"1"), (b"content-length", b"2")],
        [(b"content-length", b"12"), (b"content-type", b"text/plain")],
        [(b"content-length", b"12"), (b"transfer-encoding", b"chunked")],
        [(b"content-length", b"12"), (b"content-encoding", b"gzip")],
    ],
)
def test_framing(bad):
    media = [(b"content-type", b"application/json")]
    assert length([*media, (b"content-length", b"64")], 64) == 64
    with pytest.raises(ValueError):
        length(media + bad, 64)


@pytest.mark.parametrize(
    "change",
    [
        "missing",
        "wrong",
        "expired",
        "review",
        "origin",
        "generation",
        "workspace",
        "db",
        "closed",
        "profile",
        "journal",
    ],
)
def test_no_contact(tmp_path, change):
    with setup(tmp_path) as (g, path, s):
        if change == "review":
            with pytest.raises(Refused):
                g.authorize(s.store, path, "register", review="0" * 64, ttl=30)
        gid = approve(g, path, s, 0.3 if change == "expired" else 60)
        if change == "expired":
            time.sleep(0.35)
        if change == "wrong":
            gid = "bad"
        if change == "origin":
            g.origin = "http://127.0.0.1:9"
        if change == "generation":
            g.identity = "g2"
        if change == "closed":
            g._closed = True
        if change == "workspace":
            (tmp_path / "data").rename(tmp_path / "previous")
            (tmp_path / "data").mkdir()
            (tmp_path / "previous/records.sqlite").rename(tmp_path / "data/records.sqlite")
        if change == "db":
            (tmp_path / "data/records.sqlite").rename(tmp_path / "old")
            (tmp_path / "data/records.sqlite").touch()
        if change == "profile":
            path.write_text(path.read_text() + " ")
        if change == "journal":
            s = Service(tmp_path / "other", environ=s.environ)
        if change == "review":
            with pytest.raises(Refused):
                approve(g, path, s)
        else:
            with pytest.raises(Refused):
                run(perform(None if change == "missing" else g, path, s, gid))
        assert g.reads == g.attempts == g.admitted == 0 and not s.store.pending()


@pytest.mark.parametrize(
    "change", ["mode", "time", "rest", "authority", "payload", "steps", "absence", "secret", "query"]
)
def test_compile_limits(tmp_path, change):
    with setup(tmp_path, training) as (g, p, s):
        profile = json.loads(p.read_bytes())
        f = tmp_path / "case.json"
        sc = json.loads(f.read_bytes())
        if change == "mode":
            profile["write_boundary"]["mode"] = "external"
        if change == "time":
            profile["write_boundary"]["accepted_ms"] = "ticket"
        if change == "rest":
            sc["assertions"].pop()
        if change == "authority":
            profile["target"]["environment"] = "staging"
        if change == "payload":
            sc["mutation"]["payload"]["token"] = "token"
        if change == "steps":
            sc["steps"].append(sc["steps"][0])
        if change == "absence":
            sc["preconditions"].clear()
        if change == "secret":
            profile["evidence_sources"][1]["bearer_env"] = "KEY"
        if change == "query":
            sc["mutation"]["path"] += "?a=b"
        f.write_text(json.dumps(sc))
        p.write_text(json.dumps(profile))
        with pytest.raises(ConfigError):
            approve(g, p, s)
        assert g.reads == g.attempts == 0


@pytest.mark.parametrize("replacement", ["origin", "generation"])
def test_preapproval_substitution(tmp_path, replacement):
    with setup(tmp_path) as (g, path, s):
        profile = json.loads(path.read_bytes())
        if replacement == "origin":
            g.origin = "http://127.0.0.1:9"
            profile["connection"] = dict(base_url=g.origin, allowed_origins=[g.origin])
        else:
            g.identity = "new"
            profile["target"]["instance"] = g.identity
        path.write_text(json.dumps(profile))
        with pytest.raises(Refused, match="generation_unavailable"):
            approve(g, path, s)
        assert g.attempts == g.reads == 0


@BROWSER
def test_original_checks_retained_receipt(tmp_path):
    with setup(tmp_path) as (g, path, s):
        report = run(perform(g, path, s, approve(g, path, s)))
        assert report["verdict"] == "pass"
        with closing(sqlite3.connect(tmp_path / "data/records.sqlite")) as con:
            con.execute("UPDATE prints SET received=received+1")
            con.commit()
        actual = rows(tmp_path, "prints")
        restarted = Service(s.store.directory, environ=s.environ)
        again = restarted.reconcile_business(report["run_id"])
        assert again["historical_verdict"] == "pass" and again["recovery"] is None
        assert again["original_verification"]["reason_code"] == "exchange_storage_conflict"
        assert rows(tmp_path, "prints") == actual and g.attempts == 1
