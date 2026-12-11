#!/usr/bin/env python3
"""Acceptance checks for scripts/wsl_acceptance.sh. Every failure says what, where and what to do next.

    .venv/bin/python scripts/acceptance_lib.py precondition --state seeded --stack --broker
    .venv/bin/python scripts/acceptance_lib.py field RUN qa.classification pass
    .venv/bin/python scripts/acceptance_lib.py preview-writes-nothing RUN
    .venv/bin/python scripts/acceptance_lib.py final-correlates RUN
    .venv/bin/python scripts/acceptance_lib.py help-projection RUN
    .venv/bin/python scripts/acceptance_lib.py snapshot RUN DEST_DIR

Exit codes: 0 ok, 1 an assertion failed (the message names the evidence), 2 a precondition or
environment problem (the message names the command that fixes it), 3 an INCONCLUSIVE
verification (not a failure of the customer journey: the message says how to append another).
Standard library only; it imports nothing from the product so it also checks a half-broken install.

Provenance: replaces the 1.1 inline `field()` shell function, which raised a bare KeyError or
AssertionError traceback, stopped the script before the report was copied, and could not tell an
unsupported route from a failed check.
"""
import argparse
import functools
import json
import os
import shutil
import socket
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "http://127.0.0.1:8765"
BROKER = ("127.0.0.1", 8766)
PRICE = ROOT / "target-app/frontend/price.js"
BUG = "export function displayAmount(quote) {\n  return 100;\n}\n"
FIX = BUG.replace("return 100;", "return quote.amount;")
HELP_SNIPPET = "creates and saves your final quote"
OK, FAIL, ENV, INCONCLUSIVE = 0, 1, 2, 3


def say(kind, message, fix=None):
    print(f"{kind}: {message}", file=sys.stderr if kind != "ok" else sys.stdout)
    if fix:
        print(f"  next: {fix}", file=sys.stderr)


def state_dir():
    return Path(os.environ.get("RP_STATE") or ROOT / ".rp")


def load(run):
    path = state_dir() / "runs" / run / "report.json"
    if not path.is_file():
        say("FAIL", f"no report at {path}", "check the run id and RP_STATE; the run command prints the report path")
        raise SystemExit(FAIL)
    return json.loads(path.read_text())


def get(url, timeout=4):
    """(status, parsed-json-or-None). Network errors raise OSError with a short reason."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            body = r.read(4096)
            return r.status, _json(body)
    except urllib.error.HTTPError as e:
        return e.code, _json(e.read(4096))


def _json(body):
    try:
        return json.loads(body)
    except ValueError:
        return None


def check_precondition(state, stack, broker):
    problems = []
    source = PRICE.read_text()
    want = BUG if state == "seeded" else FIX
    if source != want:
        other = "corrected" if state == "seeded" else "seeded"
        problems.append((
            f"target source is {'not recognised' if source not in (BUG, FIX) else other}, but this stage needs the {state} state",
            "bash scripts/qa reset-display" if state == "seeded" else "run the pricing recovery once, or edit price.js to return quote.amount",
        ))
    if stack:
        try:
            status, doc = get(ORIGIN + "/api/health")
        except OSError as e:
            problems.append((f"the target is unreachable at {ORIGIN} ({type(e).__name__})", "bash scripts/engine up"))
        else:
            if status != 200 or doc != {"ready": True}:
                problems.append((f"/api/health returned HTTP {status}", "bash scripts/engine up; if it persists, docker logs the backend"))
            else:
                try:
                    status, doc = get(ORIGIN + "/api/requests/rp_probe_not_a_real_key_0")
                except OSError as e:
                    problems.append((f"key lookup unreachable ({type(e).__name__})", "bash scripts/engine up"))
                else:
                    if (status, (doc or {}).get("detail")) != (404, "request_not_found"):
                        problems.append((
                            f"/api/requests/KEY gave HTTP {status} {doc}: the running backend image has no key lookup (1.0 image) "
                            "or the route is not proxied",
                            "bash scripts/engine up   # rebuilds the backend image from this checkout",
                        ))
                served, _ = _served_price()
                if served is not None and served != source:
                    problems.append((
                        "the served price.js differs from the checkout's price.js",
                        "the frontend container may serve another checkout; bash scripts/engine down && bash scripts/engine up",
                    ))
    if broker:
        try:
            socket.create_connection(BROKER, timeout=2).close()
        except OSError:
            problems.append((f"the DevOps broker is not listening on {BROKER[0]}:{BROKER[1]}", "in a second terminal: bash scripts/engine devops-server"))
    for message, fix in problems:
        say("FAIL", message, fix)
    if not problems:
        say("ok", f"preconditions hold (state={state}{', stack' if stack else ''}{', broker' if broker else ''})")
    return ENV if problems else OK


def _served_price():
    try:
        with urllib.request.urlopen(ORIGIN + "/price.js", timeout=3) as r:
            return r.read(2048).decode(), r.status
    except (OSError, urllib.error.URLError):
        return None, None


def check_field(run, path, expected):
    doc = load(run)
    try:
        value = functools.reduce(lambda d, k: d[int(k)] if isinstance(d, list) else d[k], path.split("."), doc)
    except (KeyError, IndexError, TypeError, ValueError):
        say("FAIL", f"{path} is missing from report {run}", f"python scripts/inspect_run.py {run}")
        return FAIL
    if str(value) == expected:
        say("ok", f"{path} = {value}")
        return OK
    qa = doc.get("qa") or {}
    t = qa.get("terminal") or {}
    ver = doc.get("verification") or {}
    say("FAIL", f"{path} is {value!r}, expected {expected!r}")
    print(f"  run={run} recovery={doc.get('recovery')} qa={qa.get('classification')}/{t.get('code')} "
          f"verification={ver.get('classification')}/{ver.get('reason_code')} remediation={(doc.get('remediation') or {}).get('outcome')}", file=sys.stderr)
    if path.startswith("verification") and ver.get("classification") == "inconclusive":
        say("INCONCLUSIVE", "the customer verification was inconclusive; the original action outcome is preserved in the report",
            f"bash scripts/qa verify {run} --verifier baseline   # appends one deterministic attempt, no engine call")
        return INCONCLUSIVE
    print(f"  next: python scripts/inspect_run.py {run}", file=sys.stderr)
    return FAIL


def check_preview(run):
    doc = load(run)
    qa = doc.get("qa") or {}
    obs, sub = qa.get("observed") or {}, qa.get("submission") or {}
    key = qa.get("request_key")
    bad = []
    if obs.get("kind") != "preview":
        bad.append(f"receipt kind is {obs.get('kind')!r}, not 'preview'")
    if obs.get("posts_observed") not in (0, None):
        bad.append(f"the browser observed {obs.get('posts_observed')} POST(s) to /api/quotes during a preview journey")
    if obs.get("persisted") != "absent":
        bad.append(f"persisted is {obs.get('persisted')!r}, expected 'absent'")
    try:
        status, doc2 = get(f"{ORIGIN}/api/requests/{key}")
    except OSError as e:
        say("FAIL", f"cannot read the key lookup ({type(e).__name__})", "bash scripts/engine up")
        return ENV
    if (status, (doc2 or {}).get("detail")) != (404, "request_not_found"):
        bad.append(f"GET /api/requests/KEY returned HTTP {status}; a preview must leave no quote bound to its key")
    for b in bad:
        say("FAIL", b, f"python scripts/inspect_run.py {run}")
    if not bad:
        say("ok", f"preview wrote nothing: no POST, key lookup 404 request_not_found, dispatches={sub.get('dispatches')} (activations, not quotes)")
    return FAIL if bad else OK


def check_final(run):
    doc = load(run)
    qa = doc.get("qa") or {}
    obs = qa.get("observed") or {}
    key, quote_id = qa.get("request_key"), obs.get("quote_id")
    if not quote_id:
        say("FAIL", f"no quote id was rendered (terminal {(qa.get('terminal') or {}).get('code')})", f"python scripts/inspect_run.py {run}")
        return FAIL
    try:
        s1, bound = get(f"{ORIGIN}/api/requests/{key}")
        s2, quote = get(f"{ORIGIN}/api/quotes/{quote_id}")
    except OSError as e:
        say("FAIL", f"cannot reach the target ({type(e).__name__})", "bash scripts/engine up")
        return ENV
    bad = []
    if s1 != 200:
        bad.append(f"GET /api/requests/KEY returned HTTP {s1}: no persisted quote is bound to this journey")
    elif (bound.get("quote") or {}).get("id") != quote_id:
        bad.append("the quote bound to the request key is not the quote on the receipt")
    if s2 != 200:
        bad.append(f"GET /api/quotes/{quote_id[:8]}... returned HTTP {s2}; the receipt names a quote that does not exist")
    elif obs.get("api") and {k: quote.get(k) for k in ("id", "customer", "amount")} != {k: obs["api"].get(k) for k in ("id", "customer", "amount")}:
        bad.append("the persisted quote differs from the quote the report recorded")
    for b in bad:
        say("FAIL", b, f"python scripts/inspect_run.py {run}")
    if not bad:
        say("ok", f"final submission correlates: receipt, key lookup and quote read agree on {quote_id[:8]}...")
    return FAIL if bad else OK


def check_help(run):
    doc = load(run)
    views = (doc.get("qa") or {}).get("views") or []
    notes = [n for v in views for n in v.get("notes") or []]
    if not notes:
        say("FAIL", "no help note reached the parser from the real page (views carry no notes)",
            "run against ?ui=desk-plain with the real browser: bash scripts/qa run standard-final --variant desk-plain; check bash scripts/qa schema")
        return FAIL
    if not any(HELP_SNIPPET in n for n in notes):
        say("FAIL", "a note was projected but it is not the desk-plain help paragraph", f"python scripts/inspect_run.py --labels {run}")
        return FAIL
    say("ok", f"real-browser help-note projection: {len(notes)} note(s) reached the parser, including the final-quote explanation")
    return OK


def snapshot(run, dest):
    """Copy the report, the pre-approval report and the diff. Best effort; never raises."""
    src = state_dir() / "runs" / run
    Path(dest).mkdir(parents=True, exist_ok=True)
    copied = []
    for name in ("report.json", "report.pre-approval.json", "display.diff"):
        if (src / name).is_file():
            shutil.copy2(src / name, Path(dest) / name)
            copied.append(name)
    say("ok", f"saved {', '.join(copied) or 'nothing (run folder empty)'} to {dest}")
    return OK


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("precondition")
    s.add_argument("--state", choices=["seeded", "corrected"], required=True)
    s.add_argument("--stack", action="store_true")
    s.add_argument("--broker", action="store_true")
    s = sub.add_parser("field")
    s.add_argument("run"); s.add_argument("path"); s.add_argument("expected")
    for name in ("preview-writes-nothing", "final-correlates", "help-projection"):
        sub.add_parser(name).add_argument("run")
    s = sub.add_parser("snapshot")
    s.add_argument("run"); s.add_argument("dest")
    a = p.parse_args(argv)
    return {
        "precondition": lambda: check_precondition(a.state, a.stack, a.broker),
        "field": lambda: check_field(a.run, a.path, a.expected),
        "preview-writes-nothing": lambda: check_preview(a.run),
        "final-correlates": lambda: check_final(a.run),
        "help-projection": lambda: check_help(a.run),
        "snapshot": lambda: snapshot(a.run, a.dest),
    }[a.cmd]()


if __name__ == "__main__":
    sys.exit(main())
