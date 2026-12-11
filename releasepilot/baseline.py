"""Deterministic baseline. No model, no credentials.

This is a competent rule set over ordinary accessibility semantics, written the
way a QA engineer would script a form: pick the combobox, then pick the button by
role and accessible name. It is not weakened to favor the agent. When its rules do
not select exactly one control it abstains (AMBIGUOUS_CONTROL) instead of guessing.

Rules, in order:
 1. Select: exactly one enabled combobox is the customer selector.
 2. Click: among enabled buttons, a name containing a preview word ("preview",
    "estimate") is a preview action; otherwise a name containing a final word is a
    final-quote action. The journey intent picks the class. Exactly one match acts.
 3. Single-button page: for a final-quote intent with no name match and exactly one
    enabled button, that button is the submit control.
 4. Anything else abstains.

These word lists and rules are part of the evaluation freeze.
"""
from .accessibility import EvidenceError
from .core import Action
from .reasons import Reason

PREVIEW_WORDS = ("preview", "estimate")
FINAL_WORDS = ("final", "quote", "price", "submit", "order", "confirm")
INTENT_OF = {"final": "final_quote", "preview": "preview"}


def button_class(name):
    lowered = name.lower()
    if any(word in lowered for word in PREVIEW_WORDS):
        return "preview"
    if any(word in lowered for word in FINAL_WORDS):
        return "final"
    return None


def choose(controls, selected, contract):
    customer = contract["customer"]
    intent = contract.get("intent", "final")
    if selected != customer:
        boxes = [
            ref
            for ref, c in controls.items()
            if c["role"] == "combobox" and not c["disabled"]
        ]
        if len(boxes) != 1:
            raise EvidenceError("ambiguous_control", Reason.AMBIGUOUS_CONTROL)
        return Action(kind="select", ref=boxes[0], value=customer)
    buttons = {
        ref: c
        for ref, c in controls.items()
        if c["role"] == "button" and not c["disabled"]
    }
    named = [ref for ref, c in buttons.items() if button_class(c["label"]) == intent]
    if len(named) == 1:
        ref = named[0]
    elif not named and len(buttons) == 1 and intent == "final":
        (ref,) = buttons
    else:
        raise EvidenceError("ambiguous_control", Reason.AMBIGUOUS_CONTROL)
    return Action(kind="click", ref=ref, intent=INTENT_OF[intent])
