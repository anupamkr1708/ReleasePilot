"""Evidence records and the only code that decides whether a journey passed.

Three-valued on purpose. An assertion is *passed*, *failed* (the evidence was read and
contradicts the contract) or *indeterminate* (the evidence could not be read). Missing
evidence is never turned into either a pass or a defect.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .spec import Assertion, Scalar

Status = Literal["observed", "absent", "unavailable"]
Result = Literal["passed", "failed", "indeterminate"]
Verdict = Literal["pass", "functional_regression", "failed_request", "service_unavailable", "inconclusive"]


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evidence_id: str
    ref: str  # the name assertions use: a source id, "ui", "response:x", "before:x"
    run_id: str
    target_id: str
    scenario_id: str
    adapter: str
    type: Literal["http", "application_state", "browser_ui", "browser_network"]
    observed_at: str
    correlation_id: str | None
    status: Status
    detail: str | None = None  # stable code explaining unavailable/absent
    payload: Any = None
    unresolved: list[str] = Field(default_factory=list)  # ui fields that could not be read
    provenance: dict[str, Scalar] = Field(default_factory=dict)


class AssertionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    op: str
    evidence: str
    evidence_id: str | None
    pointer: str
    result: Result
    code: str
    expected: Any = None
    actual: Any = None


_MISSING = object()


def resolve(document: Any, pointer: str) -> Any:
    """RFC 6901. Returns the _MISSING sentinel when the path does not exist."""
    if pointer == "":
        return document
    current = document
    for token in pointer.split("/")[1:]:
        token = token.replace("~1", "/").replace("~0", "~")
        if isinstance(current, dict) and token in current:
            current = current[token]
        elif (
            isinstance(current, list)
            and len(token) <= 10
            and token.isascii()
            and token.isdecimal()
            and str(int(token)) == token
        ):
            if int(token) >= len(current):
                return _MISSING
            current = current[int(token)]
        else:
            return _MISSING
    return current


def present(document: Any, pointer: str) -> bool:
    return resolve(document, pointer) is not _MISSING


def value_at(document: Any, pointer: str) -> Any:
    found = resolve(document, pointer)
    return None if found is _MISSING else found


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def same(a: Any, b: Any) -> bool:
    """JSON equality that keeps types apart: "3" != 3 and true != 1."""
    if _number(a) and _number(b):
        return bool(a == b)
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(same(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b, strict=True))
    return bool(a == b)


def _unreadable(evidence: Evidence | None, pointer: str) -> str | None:
    if evidence is None:
        return "evidence_not_collected"
    if evidence.status == "unavailable":
        return evidence.detail or "evidence_unavailable"
    if evidence.ref == "ui":
        field = pointer.split("/")[1] if pointer.startswith("/") else ""
        if field in evidence.unresolved:
            return "ui_field_unresolved"
    return None


def evaluate(assertion: Assertion, evidence: dict[str, Evidence], correlation_id: str) -> AssertionResult:
    item = evidence.get(assertion.evidence)
    base = {
        "id": assertion.id,
        "op": assertion.op,
        "evidence": assertion.evidence,
        "evidence_id": item.evidence_id if item else None,
        "pointer": assertion.pointer,
    }

    def out(result: Result, code: str, **extra: Any) -> AssertionResult:
        return AssertionResult.model_validate({**base, "result": result, "code": code, **extra})

    reason = _unreadable(item, assertion.pointer)
    if reason or item is None:
        return out("indeterminate", reason or "evidence_not_collected")

    if assertion.op == "absent":
        if item.status == "observed":
            return out("failed", "entity_present")
        if (item.adapter, item.detail) in {("rest", "declared_absent"), ("sqlite", "no_row")}:
            return out("passed", "absence_confirmed")
        return out("indeterminate", "absence_unproven")

    expected = assertion.expected
    source = assertion.expected_from
    if source is not None:
        if source.run is not None:
            expected = correlation_id
        else:
            other = evidence.get(source.evidence or "")
            reason = _unreadable(other, source.pointer or "")
            if reason or other is None or other.status == "absent":
                return out("indeterminate", "reference_" + (reason or "absent"))
            expected = resolve(other.payload, source.pointer or "")
            if expected is _MISSING:
                return out("indeterminate", "reference_field_missing")
        if assertion.offset is not None:
            if not _number(expected):
                return out("indeterminate", "reference_not_numeric")
            expected = expected + assertion.offset

    if item.status == "absent":
        return out("failed", "entity_not_found", expected=expected)
    actual = resolve(item.payload, assertion.pointer)
    if actual is _MISSING:
        return out("failed", "field_missing", expected=expected)

    op = assertion.op
    if op == "exists":
        ok = True
    elif op == "equals":
        ok = same(actual, expected)
    elif op == "not_equals":
        ok = not same(actual, expected)
    elif op == "length_equals":
        ok = isinstance(actual, list) and same(len(actual), expected)
    elif op == "matches_schema":
        from jsonschema import Draft202012Validator

        ok = not list(Draft202012Validator(expected).iter_errors(actual))
    else:
        if not _number(actual) or not _number(expected):
            return out("failed", "not_numeric", expected=expected, actual=actual)
        ok = {
            "gt": actual > expected,
            "gte": actual >= expected,
            "lt": actual < expected,
            "lte": actual <= expected,
        }[op]
    if isinstance(actual, (dict, list)):
        actual = len(actual)
    return out(
        "passed" if ok else "failed", "ok" if ok else "assertion_failed", expected=expected, actual=actual
    )


def verdict(results: list[AssertionResult]) -> tuple[Verdict, str]:
    """An observed HTTP error is a fact on its own; otherwise any gap means inconclusive."""
    for r in results:
        if (
            r.result == "failed"
            and r.evidence.startswith("response:")
            and r.pointer == "/status"
            and _number(r.actual)
            and r.actual >= 400
        ):
            return "failed_request", "response_failed"
    if any(r.result == "indeterminate" for r in results):
        return "inconclusive", "evidence_incomplete"
    if not results:
        return "inconclusive", "nothing_asserted"
    if any(r.result == "failed" for r in results):
        return "functional_regression", "assertion_failed"
    return "pass", "all_assertions_passed"
