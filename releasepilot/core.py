import hashlib
import json
import os
import re
import secrets
import tempfile
import tomllib
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, NamedTuple
from pydantic import BaseModel, ConfigDict, Field
from .reasons import Reason

ROOT = Path(__file__).resolve().parents[1]
CFG = tomllib.loads((ROOT / "config/local.toml").read_text())
# Keys added in 1.1 fall back to defaults so an older local config still loads.
L = {"submissions": 3, "reconcile_polls": 3, "reconcile_seconds": 4, "poll_seconds": 0.25, **CFG["limits"]}
T = CFG["target"]
if T["origin"] != "http://127.0.0.1:8765" or (T["project"], T["service"]) != (
    "releasepilot",
    "backend",
):
    raise ValueError("Only the local target profile is supported")
CONTRACT = json.loads((ROOT / "config/scenarios.json").read_text())
PRICE = ROOT / "target-app/frontend/price.js"
BUG = "export function displayAmount(quote) {\n  return 100;\n}\n"
FIX = BUG.replace("return 100;", "return quote.amount;")
Origin = Literal["live", "fixture_replay"]
Verdict = Literal[
    "pass",
    "functional_regression",
    "failed_request",
    "service_unavailable",
    "inconclusive",
]
# Page variants known to the developer. The frontend accepts only names it
# registers; an operator can add one there without touching this list because
# the CLI validates the shape, not membership.
VARIANT_RE = r"^[a-z0-9][a-z0-9-]{0,31}$"
REQUEST_KEY_RE = r"^[A-Za-z0-9_-]{16,64}$"


def now():
    return datetime.now(timezone.utc).isoformat()


def home():
    p = Path(os.environ.get("RP_STATE", ROOT / ".rp")).resolve()
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    return p


def run_id(s):
    if str(uuid.UUID(s)) != s:
        raise ValueError("Expected canonical run UUID")
    return s


def folder(rid):
    return home() / "runs" / run_id(rid)


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        f.write(data.encode())
        f.flush()
        os.fsync(f.fileno())
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def save(path, obj):
    atomic(path, json.dumps(obj, indent=2, ensure_ascii=True) + "\n")


def digest(s):
    return hashlib.sha256(s.encode()).hexdigest()


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Action(Strict):
    """One typed planner action. Fields other than `kind` are validated per kind."""

    kind: Literal["inspect", "select", "click", "finished", "blocked"]
    ref: str | None = Field(default=None, pattern=r"^e[0-9]{1,6}$")
    value: Literal["standard", "member"] | None = None
    # click only: which business action the planner believes it is requesting.
    intent: Literal["final_quote", "preview"] | None = None
    # blocked only: why it will not act. Enumerated so no model prose is stored.
    # "unspecified" (1.2): the model abstained without naming one of the three reasons.
    why: Literal["ambiguous_controls", "no_matching_control", "goal_unsupported", "unspecified"] | None = None


class Quote(Strict):
    id: str = Field(pattern="^[a-f0-9]{32}$")
    customer: Literal["member", "standard"]
    amount: int = Field(strict=True, ge=0)
    currency: Literal["INR"]


class Estimate(Strict):
    customer: Literal["member", "standard"]
    amount: int = Field(strict=True, ge=0)
    currency: Literal["INR"]


class Observation(Strict):
    customer: Literal["member", "standard"] | None = None
    quote_id: str | None = Field(default=None, pattern="^[a-f0-9]{32}$")
    displayed: int | None = Field(default=None, ge=0)
    http: int | None = None
    api: Quote | None = None
    source: Literal["correlated_get", "estimate_get"] | None = None
    network_status: int | None = None
    console_errors: int | None = None
    # Added in 1.1. All optional so reports written by 1.0 stay valid.
    kind: Literal["quote", "preview"] | None = None
    ui_state: Literal["pending", "outcome_unknown"] | None = None
    posts_observed: int | None = None
    keyed: Quote | None = None  # read-only lookup by this journey's request key
    persisted: Literal["present", "absent", "unknown"] | None = None
    estimate: Estimate | None = None


class IncidentPayload(Strict):
    run_id: str
    scenario: str
    contract_version: str
    target_release: str
    classification: Verdict
    expected_inr: int
    observed: Observation
    evidence_ids: list[str]


class Assessment(NamedTuple):
    verdict: str
    message: str
    code: Reason


def _inconclusive(message, code):
    return Assessment("inconclusive", message, code)


def _preview(contract, obs):
    want = contract["customer"]
    if obs.posts_observed or obs.kind == "quote" or obs.persisted == "present":
        return _inconclusive(
            "A preview goal must not submit a final quote.", Reason.WRONG_BUSINESS_ACTION
        )
    if obs.kind != "preview" or obs.customer != want:
        wrong = obs.customer not in (None, want)
        return _inconclusive(
            "The requested preview was not evidenced.",
            Reason.WRONG_CUSTOMER if wrong else Reason.EVIDENCE_MISSING,
        )
    if obs.http is None or obs.network_status != obs.http:
        return _inconclusive(
            "Missing matching status for the browser estimate request.",
            Reason.EVIDENCE_MISSING,
        )
    if 400 <= obs.http < 600:
        return Assessment(
            "failed_request",
            "Browser receipt and request confirm a failed estimate request.",
            Reason.ASSERTION_FAILED_REQUEST,
        )
    if obs.http != 200 or obs.estimate is None or obs.displayed is None:
        return _inconclusive(
            "Missing successful estimate or independent estimate read.",
            Reason.EVIDENCE_MISSING,
        )
    if obs.estimate.customer != obs.customer:
        return _inconclusive("Estimate customer does not match.", Reason.EVIDENCE_MISMATCH)
    if obs.estimate.amount != contract["expected"] or obs.displayed != contract["expected"]:
        return Assessment(
            "functional_regression",
            "At least one observed INR amount differs from contract.",
            Reason.ASSERTION_REGRESSION,
        )
    return Assessment(
        "pass",
        "Visible and independently read INR estimates match the contract for this customer.",
        Reason.ASSERTION_PASS,
    )


def assess(contract, obs):
    """Business verdict with a typed code. A model never reaches this function.

    For a final quote the evidence replacing the 1.0 assumption of exactly one
    observed POST is: a receipt, the quote read by its id, and the quote read by
    this journey's own request key all naming the same quote, with the browser's
    last POST status equal to the receipt status.
    """
    want = contract["customer"]
    if obs.keyed is not None and obs.keyed.customer != want:
        return _inconclusive(
            "The persisted request is for a different customer.", Reason.WRONG_CUSTOMER
        )
    if contract.get("intent", "final") == "preview":
        return _preview(contract, obs)
    if obs.kind == "preview":
        return _inconclusive(
            "A preview does not satisfy a final quote.", Reason.WRONG_BUSINESS_ACTION
        )
    if obs.persisted == "present" and obs.quote_id is None:
        return _inconclusive(
            "Write confirmed, but no trustworthy receipt was rendered. UI verification is inconclusive.",
            Reason.SUBMISSION_PERSISTED_UNVERIFIED,
        )
    if obs.customer != want:
        return _inconclusive(
            "The requested customer was not evidenced.",
            Reason.EVIDENCE_MISSING if obs.customer is None else Reason.WRONG_CUSTOMER,
        )
    if obs.http is None or obs.network_status != obs.http:
        return _inconclusive(
            "Missing matching status for the browser POST.", Reason.EVIDENCE_MISSING
        )
    if obs.http == 409:
        return _inconclusive(
            "The request key was reused for different request data; this is not an application incident.",
            Reason.WRONG_BUSINESS_ACTION,
        )
    if 400 <= obs.http < 600:
        return Assessment(
            "failed_request",
            "Browser receipt and POST confirm a failed quote request.",
            Reason.ASSERTION_FAILED_REQUEST,
        )
    if obs.http != 200 or obs.api is None or obs.displayed is None:
        return _inconclusive(
            "Missing successful quote or correlated API evidence.", Reason.EVIDENCE_MISSING
        )
    if (obs.api.id, obs.api.customer) != (obs.quote_id, obs.customer):
        return _inconclusive(
            "Quote identity or customer does not match.", Reason.EVIDENCE_MISMATCH
        )
    if obs.persisted == "absent" or (
        obs.persisted == "present" and (obs.keyed is None or obs.keyed.id != obs.quote_id)
    ):
        return _inconclusive(
            "The receipt names a quote that is not bound to this journey's request.",
            Reason.EVIDENCE_MISMATCH,
        )
    if obs.persisted == "unknown":
        return _inconclusive(
            "The quote could not be tied to this journey's request.", Reason.EVIDENCE_MISSING
        )
    if obs.api.amount != contract["expected"] or obs.displayed != contract["expected"]:
        return Assessment(
            "functional_regression",
            "At least one observed INR amount differs from contract.",
            Reason.ASSERTION_REGRESSION,
        )
    return Assessment(
        "pass",
        "Visible and persisted INR amounts match the contract for this customer.",
        Reason.ASSERTION_PASS,
    )


def classify(contract, obs):
    """1.0-compatible (verdict, message) view of assess()."""
    a = assess(contract, obs)
    return a.verdict, a.message


def new_request_key():
    """Opaque per-journey request identifier. Generated by trusted runner code only."""
    return "rp_" + secrets.token_urlsafe(18)


def target_version():
    root = ROOT / "target-app"
    files = sorted(
        p
        for p in root.rglob("*")
        if p.is_file()
        and "__pycache__" not in p.parts
        and p.suffix not in {".pyc", ".sqlite"}
    )
    h = hashlib.sha256()
    for p in files:
        h.update(
            p.relative_to(root).as_posix().encode() + b"\0" + p.read_bytes() + b"\0"
        )
    return h.hexdigest()
