#!/usr/bin/env python3
"""Opt-in real-provider smoke test for the hosted action boundary. NOT part of CI or pytest.

    .venv/bin/python scripts/provider_smoke.py --plan
    RP_PROVIDER_SMOKE=1 .venv/bin/python scripts/provider_smoke.py --provider gemini
    RP_PROVIDER_SMOKE=1 .venv/bin/python scripts/provider_smoke.py --provider gemini --provider groq --max-calls 2

Guards, all explicit:
  * does nothing unless RP_PROVIDER_SMOKE=1 and each named provider's key is set;
  * providers are named one by one (--provider); there is no "all";
  * a hard ceiling on provider attempts per provider (--max-calls, default 2, at most 4)
    covers BOTH probes and any correction; it is enforced through the same L["model_calls"]
    budget the product uses, so a refused choice cannot trigger extra spend;
  * the output is one JSON document per provider: typed outcome, safe field names, finish
    reason, token counts and elapsed time. No prompt, payload, header or key is printed or stored.

Two probes per provider, built from the real candidate generator on a recorded page shape:
  1. select step  : a page with a customer selector. A valid answer chooses the select candidate.
  2. click step   : the `desk-plain` page (unfamiliar names plus a help note). A valid answer
                    chooses the click whose effect the goal needs, with the matching declared effect.
A probe passes when trusted code resolves the pick to the expected action kind WITHOUT a refusal
or a correction. An abstention on probe 2 is reported as `abstained`, not as a pass.
"""
import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PROBES = (
    ("select_step", "standard-final", "desk", "select"),
    ("click_step_with_help", "standard-final", "desk-plain", "click"),
)
KEYS = {"gemini": "GEMINI_API_KEY", "groq": "GROQ_API_KEY"}
SAFE = ("provider", "model", "outcome", "reason_code", "validation", "raw_kind", "output_fields",
        "finish_reason", "error_code", "choice_kind", "declared_effect", "normalized",
        "unexpected_fields", "permitted_actions", "correction", "total_tokens", "elapsed_s")


def page_for(variant, selected):
    """Render the shape a real snapshot would have, through the project's own parser."""
    from releasepilot import replay
    from releasepilot.accessibility import parse_page
    from releasepilot.core import T

    data = dict(replay.DATA["clean"])
    s = replay.Session(data, replay.MemoryBackend(data))
    s.url = T["origin"] + "/?ui=" + variant
    s.selected = selected
    return parse_page(s._render(), s.url)


async def probe(provider, name, scenario, variant, expect, max_calls):
    from releasepilot import model
    from releasepilot.contract import candidates
    from releasepilot.core import CONTRACT, L

    contract = CONTRACT["journeys"][scenario]
    selected = None if expect == "select" else contract["customer"]
    page = page_for(variant, selected)
    offered = candidates(page.controls, page.selected, contract, 1)
    view = {
        "controls": page.controls, "selected": page.selected, "receipt": page.obs.model_dump(exclude_none=True),
        "epoch": 1, "candidates": [c.for_model() for c in offered],
        **({"notes": page.notes} if page.notes else {}),
    }
    ctx = {"candidates": offered, "epoch": 1, "intent": contract.get("intent", "final")}
    calls, began = [], time.monotonic()
    saved, L["model_calls"] = L["model_calls"], max_calls  # the ceiling is the product's own budget
    try:
        try:
            action = await model.decide(contract["goal"], view, "Opened documented journey.", calls, enabled=[provider], context=ctx)
            kind, error = action.kind, None
        except Exception as exc:  # EvidenceError carries a typed code; nothing else is printed
            kind, error = None, {"error": str(exc)[:60], "code": getattr(getattr(exc, "code", None), "value", None)}
    finally:
        L["model_calls"] = saved
    corrected = any(c.get("correction") for c in calls)
    verdict = "pass" if kind == expect and not corrected else (
        "abstained" if kind == "blocked" else "corrected" if corrected and kind == expect else "fail")
    return {
        "probe": name, "expected_kind": expect, "resolved_kind": kind, "verdict": verdict, **(error or {}),
        "attempts": [{k: c.get(k) for k in SAFE if c.get(k) not in (None, [])} for c in calls],
        "elapsed_s": round(time.monotonic() - began, 3),
    }


async def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--provider", action="append", choices=sorted(KEYS), default=[], help="repeat to name each provider")
    ap.add_argument("--max-calls", type=int, default=2, choices=range(1, 5), help="attempt ceiling per probe and provider")
    ap.add_argument("--plan", action="store_true", help="print what would run and stop")
    a = ap.parse_args(argv)
    from dotenv import load_dotenv
    from releasepilot.core import CFG

    load_dotenv(ROOT / ".env", override=False)
    os.environ["LANGSMITH_TRACING"] = os.environ["LANGCHAIN_TRACING_V2"] = "false"
    plan = {
        "providers": {p: CFG["models"][p] for p in a.provider},
        "probes": [p[0] for p in PROBES],
        "max_attempts_total": len(a.provider) * len(PROBES) * a.max_calls,
        "note": "Typical use is one attempt per probe. The ceiling also bounds a correction or a fallback.",
    }
    if a.plan or not a.provider:
        print(json.dumps(plan, indent=2))
        return 0 if a.plan else 2
    if os.getenv("RP_PROVIDER_SMOKE") != "1":
        print("Refusing: set RP_PROVIDER_SMOKE=1 to confirm you intend to spend provider quota.", file=sys.stderr)
        return 2
    missing = [p for p in a.provider if not os.getenv(KEYS[p])]
    if missing:
        print(f"Missing key for: {', '.join(missing)} (load .env first: set -a; source .env; set +a)", file=sys.stderr)
        return 2
    out, bad = {"plan": plan, "results": []}, 0
    for provider in a.provider:
        results = [await probe(provider, n, s, v, e, a.max_calls) for n, s, v, e in PROBES]
        bad += sum(r["verdict"] == "fail" for r in results)
        out["results"].append({"provider": provider, "model": CFG["models"][provider], "probes": results})
    dest = ROOT / ".rp/smoke"
    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    (dest / f"provider-smoke-{stamp}.json").write_text(json.dumps(out, indent=2) + "\n")
    print(json.dumps(out, indent=2))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
