"""Planner action contract ``rp.action.v2``.

1.1 asked a hosted model to emit the executor's own typed action: five kinds, an
element reference, a value, an intent and a reason, with several fields that are only
legal for some kinds. The schema could not express those rules, so a model that filled
``intent`` on a ``select`` produced a well-formed JSON object that trusted code then
refused (``unexpected_intent``, zero dispatches). 1.2 shrinks the model's job to
*choosing from a list that trusted code built from the current observation*.

Wire schema (what a provider is asked for): three required string fields.

    choice   a candidate id offered for THIS snapshot, or ``inspect``, or ``abstain``
    effect   what the model believes a chosen click does: saves_quote | estimate_only | none
    reason   only for ``abstain``: ambiguous_controls | no_matching_control | goal_unsupported | none

The schema uses only ``type``, ``properties``, ``required``, ``enum``, ``description``
and ``title``: no ``anyOf``, ``pattern``, ``default`` or ``additionalProperties``, the
JSON-Schema keywords the two pinned adapters translate least uniformly. A test pins it.

Trusted code, not the model, owns everything else:

* candidate ids are scoped to one snapshot (``s<epoch>c<n>``); an id from an earlier
  snapshot is ``stale_candidate``, an id never offered is ``unknown_candidate``;
* Playwright element references never reach the model, so it cannot name one;
* fields that do not apply to the chosen action are ignored and listed as
  ``normalized`` rather than refused: they carry no meaning, so refusing them only
  converted harmless noise into an inconclusive run;
* the *declared* effect of a click is compared with the goal before dispatch. It is a
  claim by the model. What the page actually did is observed afterwards by the
  deterministic assertions and recorded separately (``observed_effect``).
"""
import hashlib
import json
import re
from dataclasses import dataclass
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
from .accessibility import EvidenceError
from .core import Action
from .reasons import ABSTAIN_REASONS, Reason

CONTRACT_VERSION = "rp.action.v2"
CANDIDATE_ID = re.compile(r"^s(\d{1,4})c(\d{1,2})$")
SAFE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,23}$")
EFFECT_OF_INTENT = {"final": "saves_quote", "preview": "estimate_only"}
INTENT_OF_EFFECT = {"saves_quote": "final_quote", "estimate_only": "preview"}
MAX_FIELD_NAMES = 8


WIRE_FIELDS = ("choice", "effect", "reason")


class Pick(BaseModel):
    """Choose one candidate id, or inspect, or abstain; declare the effect of a click."""

    # extra="ignore": the schema then carries no `additionalProperties` keyword. Unexpected
    # fields are not lost: model.shape_of() records their NAMES from the raw output.
    model_config = ConfigDict(extra="ignore")

    choice: str = Field(
        description="A candidate id from the candidates list, or the word inspect, or the word abstain."
    )
    effect: Literal["saves_quote", "estimate_only", "none"] = Field(
        description="For a click: saves_quote if it creates a saved quote, estimate_only if it only shows a price. Otherwise none."
    )
    reason: Literal["ambiguous_controls", "no_matching_control", "goal_unsupported", "none"] = Field(
        description="Only when choice is abstain: why. Otherwise none."
    )


def wire_schema():
    """The JSON Schema sent to providers, exactly as the adapters will see it."""
    return Pick.model_json_schema()


def schema_sha256():
    return hashlib.sha256(json.dumps(wire_schema(), sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class Candidate:
    """One action trusted code is willing to execute on this snapshot."""

    id: str
    op: Literal["select", "click"]
    ref: str  # Playwright element reference. Never serialized for the model.
    label: str  # untrusted page text
    value: str | None = None  # select only; always the customer the journey declares

    def for_model(self):
        out = {"id": self.id, "action": self.op, "control": self.label}
        if self.value is not None:
            out["value"] = self.value
        return out


def candidates(controls, selected, contract, epoch):
    """Build the permitted action set from the actual bounded observation and the journey.

    The select value comes from the declared journey, never from the model. Buttons are
    offered only once the declared customer is selected, so a click can never precede it.
    """
    customer = contract["customer"]
    out, n = [], 0
    if selected != customer:
        for ref, c in controls.items():
            if c["role"] == "combobox" and not c["disabled"]:
                n += 1
                out.append(Candidate(f"s{epoch}c{n}", "select", ref, c["label"], customer))
        return out
    for ref, c in controls.items():
        if c["role"] == "button" and not c["disabled"]:
            n += 1
            out.append(Candidate(f"s{epoch}c{n}", "click", ref, c["label"]))
    return out


class Rejection(EvidenceError):
    """A pre-dispatch refusal of a model choice. Never a side effect. ``detail`` is safe text."""

    def __init__(self, code, detail, normalized=()):
        super().__init__(detail, code)
        self.detail, self.normalized = detail, tuple(normalized)


def resolve(pick, offered, epoch, goal_intent):
    """Turn a wire pick into the executor's Action, or raise Rejection.

    Returns (Action, normalized) where `normalized` lists wire fields that were ignored
    because they do not apply to the chosen action.
    """
    choice = (pick.choice or "").strip()
    normalized = []
    match = CANDIDATE_ID.fullmatch(choice)
    if match:
        by_id = {c.id: c for c in offered}
        if int(match[1]) != epoch:
            raise Rejection(Reason.STALE_CANDIDATE, "candidate_from_earlier_snapshot")
        if choice not in by_id:
            raise Rejection(Reason.UNKNOWN_CANDIDATE, "candidate_not_offered")
        picked = by_id[choice]
        if pick.reason != "none":
            normalized.append("reason")
        if picked.op == "select":
            if pick.effect != "none":
                normalized.append("effect")
            return Action(kind="select", ref=picked.ref, value=picked.value), normalized
        want = EFFECT_OF_INTENT[goal_intent]
        if pick.effect == "none":
            raise Rejection(Reason.INCOMPATIBLE_FIELDS, "click_without_declared_effect", normalized)
        if pick.effect != want:
            raise Rejection(Reason.DECLARED_INTENT_MISMATCH, "declared_effect_differs_from_goal", normalized)
        return Action(kind="click", ref=picked.ref, intent=INTENT_OF_EFFECT[pick.effect]), normalized
    if choice == "inspect":
        if pick.effect != "none":
            normalized.append("effect")
        if pick.reason != "none":
            normalized.append("reason")
        return Action(kind="inspect"), normalized
    if choice == "abstain":
        if pick.effect != "none":
            normalized.append("effect")
        why = pick.reason if pick.reason in ABSTAIN_REASONS else "unspecified"
        return Action(kind="blocked", why=why), normalized
    raise Rejection(Reason.UNKNOWN_CANDIDATE, "choice_not_in_contract")


def field_names(extra):
    """Safe names only: bounded, identifier-shaped. Values are never read."""
    names = []
    for key in list(extra or {})[:MAX_FIELD_NAMES]:
        names.append(key if isinstance(key, str) and SAFE_NAME.fullmatch(key) else "?")
    return names
