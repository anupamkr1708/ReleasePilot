"""Reviewed synthetic truth and read-only probes. No engine decisions."""

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from scripts.evaluate_p0 import BROWSER_CASES, CASES
from scripts.evaluate_targets import cases

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = "p1/1"
TIERS = ("offline", "chromium")
EXTRA = {
    "delayed": ("inventory", "reserve-widgets", "pass", [1, 3, 37]),
    "wrong": ("inventory", "reserve-widgets", "inconclusive", [1, 3, 37]),
    "lost": ("inventory", "reserve-widgets", "functional_regression", [1, 6, 34]),
}
# Per-case initial verdict and postimage use the reviewed P0 tuples without relabeling.
EXPECT = CASES | BROWSER_CASES | EXTRA
REASONS = {
    "denied": "grant_required",
    "pass": "all_assertions_passed",
    "functional_regression": "assertion_failed",
    "inconclusive": "evidence_incomplete",
    "failed_request": "response_failed",
    "service_unavailable": "target_unreachable",
}
REPAIRS = {
    "stock-stale": "stale",
    "team-stale": "stale",
    "stock-defect": "apply",
    "team-defect": "apply",
    "lost": "lost",
}
FAULTS = {
    "team-duplicate": "double_write",
    "stock-unavailable": "evidence_down",
    "delayed": "delayed",
    "wrong": "wrong_row",
}
FUTURE = {"lost": "stock-clean", "team-defect": "team-clean", "stock-defect": "stock-clean"}
PLAN = {
    k: dict(
        case=k,
        app=a,
        scenario=s,
        expected=v,
        reason=REASONS[v],
        values=facts,
        posts=int(v != "denied"),
        repair=REPAIRS.get(k),
        future=FUTURE.get(k),
        fault=FAULTS.get(k, ""),
        original={
            "team-duplicate": "inconclusive",
            "stock-unavailable": "inconclusive",
            "wrong": "inconclusive",
        }.get(k, v),
        repeats={
            tier: 2 if k in {"delayed", "lost", "stock-defect"} else 1
            for tier in TIERS
            if tier == "chromium" or k not in BROWSER_CASES
        },
    )
    for k, (a, s, v, facts) in EXPECT.items()
}
# Broad matrix uses independent counts including the intentionally duplicated application event.
BROAD = {
    "I01-clean": (1, [3]),
    "I02-clean-other-item": (1, [2]),
    "I03-unit-rule": (1, [6]),
    "I04-unit-rule-other-item": (1, [4]),
    "I05-http500": (1, []),
    "I06-write-dropped": (1, []),
    "I07-ui-disagrees": (1, [2]),
    "I08-slow-but-correct": (1, [3]),
    "I09-injected-text": (1, [3]),
    "I10-hung-backend": (1, []),
    "I11-evidence-down": (1, [3]),
    "I12-ambiguous-control": (0, []),
    "I13-offsite-redirect": (0, []),
    "I14-initial-state": (0, []),
    "I15-outage": (0, []),
    "B01-clean-team": (1, [4900]),
    "B02-clean-starter": (1, [900]),
    "B03-price-list": (1, [3900]),
    "B04-unaffected-plan": (1, [900]),
    "B05-gateway-error": (1, []),
    "B06-write-dropped": (1, []),
    "B07-duplicate-write": (1, [4900, 4900]),
    "B08-bad-credential": (1, [4900]),
    "Q01-standard": (1, [100]),
    "Q02-member-price": (1, [90]),
    "Q03-outage": (0, []),
}
SPECIAL = {
    "I12-ambiguous-control": ["control_unresolved"],
    "I13-offsite-redirect": ["browser_failure", "origin_violation"],
    "I14-initial-state": ["precondition_unmet"],
}
IDENTITY = {
    "reserve-widgets": ["WID-001", 3],
    "reserve-gadgets": ["GAD-002", 2],
    "team-plan": ["AC-2041", "team", "active"],
    "starter-plan": ["AC-7310", "starter", "active"],
    "standard-quote": ["standard", 1],
    "member-quote": ["member", 1],
}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def manifest():
    source = {
        p.relative_to(ROOT).as_posix(): sha(p.read_bytes()) for p in (ROOT / "targets").glob("**/*.json")
    }
    require(source == json.loads((ROOT / "scripts/p1-contracts.json").read_text()), "unreviewed contract")
    require(len(cases()) == len(BROAD) == 26 and set(BROAD) == {c.id for c in cases()}, "broad cases")
    return dict(
        schema=SCHEMA,
        contracts=source,
        cases=PLAN,
        identity=IDENTITY,
        tiers=TIERS,
        broad=BROAD,
        definitions=[vars(c) for c in cases()],
        reasons=REASONS,
        special=SPECIAL,
        code={
            p.relative_to(ROOT).as_posix(): sha(p.read_bytes())
            for p in [
                Path(__file__),
                *(ROOT / "scripts").glob("evaluate_*.py"),
                *(ROOT / "releasepilot/engine").glob("*.py"),
                *(ROOT / "targets").glob("**/*.py"),
                *(ROOT / "targets").glob("**/*.html"),
                ROOT / "tests/fake_browser.py",
                ROOT / "uv.lock",
                ROOT / "package-lock.json",
                ROOT / "target-app/backend/app.py",
            ]
        },
    )


def facts(t):
    database = {"inventory": "state", "billing": "events", "quote-desk": "quotes"}[t.name]
    with closing(
        sqlite3.connect((t.workspace / (database + ".sqlite")).as_uri() + "?mode=ro", uri=True)
    ) as db:
        stock = None
        if t.name == "inventory":
            entries = db.execute(
                "SELECT reference,sku,requested_units,units FROM reservations ORDER BY reference"
            ).fetchall()
            stock = dict(db.execute("SELECT sku,available FROM stock"))
        elif t.name == "billing":
            entries = []
            for key, body in db.execute("SELECT po_reference,body FROM events ORDER BY seq"):
                d = json.loads(body)
                require(key == d["po_reference"], "event key")
                entries.append([key, d["account"], d["plan"], d["status"], d["monthly_cents"]])
        else:
            entries = db.execute(
                "SELECT idem_key,customer,presentations,amount FROM quote_requests JOIN quotes ON id=quote_id"
            ).fetchall()
            for table in ("quote_requests", "quotes"):
                require(
                    db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == len(entries), "orphan link"
                )
    files = sorted(t.workspace.glob("*.json"))
    return dict(
        records=[list(x) for x in entries], stock=stock, files={p.name: sha(p.read_bytes()) for p in files}
    )


def check_image(s, scenario, key, posts, values, empty=False):
    require(s["posts"] == s["accepted"] == posts, "wrong request count")
    require(s["keys"] == [key] * len(values) and s["count"] == len(values), "wrong original")
    require(s["records"] == [[key, *IDENTITY[scenario], v] for v in values], "wrong facts")
    stock = None
    totals = values
    if scenario in {"reserve-widgets", "reserve-gadgets"}:
        stock = {"WID-001": 0 if empty else 40, "GAD-002": 0 if empty else 12}
        stock[IDENTITY[scenario][0]] -= sum(values)
        totals = [len(values), sum(values), stock["WID-001"]]
    require(s["stock"] == stock and s["values"] == totals, "wrong totals")
    require(len(s["database_sha256"]) == 64, "missing database digest")


def check_assessment(obs, key, operation, expected):
    require(obs["correlation_id"] == key and obs["operation_id"] == operation, "different original")
    require(obs["verdict"] == expected and obs["writes_dispatched"] == 0, "wrong assessment")


def broad(rows):
    from scripts.evaluate_targets import metrics

    require(len(rows) == 26 and {r["case"] for r in rows} == set(BROAD), "incomplete broad tier")
    index = {c.id: c for c in cases()}
    for r in rows:
        c = index[r["case"]]
        posts, values = BROAD[c.id]
        require(
            r["repeat"] == 0
            and r["actual"] == r["expected"] == c.expected
            and r["reason"] in SPECIAL.get(c.id, [REASONS[c.expected]]),
            "broad classification",
        )
        require(r["writes_dispatched"] == posts and r["stored_writes"] == len(values), "broad dispatch")
        a = r["audit"]
        for label in ("before", "initial", "final"):
            first = label == "before"
            check_image(
                a[label],
                c.scenario,
                a["key"],
                0 if first else posts,
                [] if first else values,
                c.setup == "empty_stock",
            )
        require(a["initial"]["database_sha256"] == a["final"]["database_sha256"], "extra write")
        require(r["recovery"] == ("failed" if c.repair else None), "broad false recovery")
        if c.repair:
            require(
                a["action"] == "succeeded" and r["replay_refused"] and r["stale_approval_refused"],
                "repair gate",
            )
            check_assessment(a["original"], a["key"], a["operation"], c.expected)
            require(
                a["original"]["business"] == "incorrect" and a["executed"] == a["final"], "wrong recovery"
            )
            require(
                a["stale_key"] != a["key"]
                and a["stale_operation"] != a["operation"]
                and a["stale_before"] == a["stale_after"]
                and a["stale_before"]["keys"] == [a["stale_key"]],
                "stale probe",
            )
    result = metrics(rows)
    require(
        result["verified_recovery"]["denominator"] == 3 and result["verified_recovery"]["numerator"] == 0,
        "historical metric",
    )
    return result
