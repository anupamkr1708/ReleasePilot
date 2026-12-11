#!/usr/bin/env python3
"""Host reproduction of the two 1.1 hosted-boundary signatures, with NO network and NO keys.

    .venv/bin/python scripts/repro_hosted_boundary.py --root ~/releasepilot-1.1/releasepilot

Runs the ROOT checkout's own schema binding, structured-output parser, action validation and
journey loop. Only the provider's network call is replaced by a Gemini-shaped JSON answer:

  x6       the first action is a select that also carries `intent` (a field that belongs to clicks)
  pricing  the click declares intent `preview` on a final-quote goal

Observed on the 1.1 code (this is the hypothesis the saved reports point to, reproduced, not
proven for the hosted model: only the saved `choices` of the real runs can show what Gemini sent):

  x6       inconclusive  invalid_action          control       unexpected_intent         dispatches 0
  pricing  inconclusive  wrong_business_action   wrong_action  declared_intent_mismatch  dispatches 0

Those are exactly the terminal codes in the December 7 reports. The second is mislabelled in 1.1:
nothing was dispatched, so no business action was wrong. 1.2 reports it as declared_intent_mismatch
(category control), and for the first it ignores a field that does not apply to a select.
Only meaningful against a 1.1 checkout (the contract it exercises was replaced in 1.2).
"""
import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument("--root", required=True, help="a ReleasePilot 1.1 checkout (the directory containing releasepilot/)")
a = ap.parse_args()
root = Path(a.root).expanduser().resolve()
sys.path.insert(0, str(root))
os.environ.setdefault("GEMINI_API_KEY", "not-a-real-key")
from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402
from langchain_google_genai import ChatGoogleGenerativeAI  # noqa: E402
import releasepilot  # noqa: E402

if not Path(releasepilot.__file__).resolve().is_relative_to(root):
    sys.exit(f"imported {releasepilot.__file__}, not the checkout at {root}; run with that checkout's .venv/bin/python")
from releasepilot import model, replay  # noqa: E402

if (root / "releasepilot/contract.py").exists():
    sys.exit("this checkout already has the rp.action.v2 contract; the reproduction applies to 1.1 only")

ANSWERS = {
    "x6": ("standard-final", "desk-plain", [{"kind": "select", "ref": "e17", "value": "standard", "intent": "final_quote"}]),
    "pricing": ("member", "default", [{"kind": "select", "ref": "e17", "value": "member"}, {"kind": "click", "ref": "e32", "intent": "preview"}]),
}


def run(name):
    scenario, variant, answers = ANSWERS[name]
    queue = list(answers)

    async def _agenerate(self, messages, stop=None, run_manager=None, **kw):
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=json.dumps(queue.pop(0))))])

    ChatGoogleGenerativeAI._agenerate = _agenerate
    original = replay.decide

    async def planner(goal, view, previous, calls, *rest):
        return await model.decide(goal, view, previous, calls, model.client, ["gemini"])

    replay.decide = planner
    try:
        q = asyncio.run(replay.run(scenario, "agent", variant, "clean"))
    finally:
        replay.decide = original
    t = q["terminal"]
    print(f"{name:8} {q['classification']:13} {t['code']:22} {t['category']:13} {t['message']:26} dispatches {q['submission']['dispatches']}")


for case in ANSWERS:
    run(case)
