"""Versioned target profiles and scenario contracts (schema_version "3").

Files are JSON. Unknown fields and duplicate keys are errors, so a typo never silently
becomes "no check". Cross-reference rules below reject contracts that could report a
pass without independent evidence.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .budget import remaining
from .errors import ConfigError

SCHEMA_VERSION = "3"
MAX_FILE_BYTES = 65_536

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")]
SqlName = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")]
EnvName = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]{0,63}$")]
InputValue = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,63}$")]
Sha256 = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Version = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")]
PLACEHOLDER = re.compile(r"\{([^{}]*)\}")
Scalar = str | int | float | bool | None


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


# ---------------------------------------------------------------- profile


Effect = Literal["read_only", "test_write", "destructive_test_write", "remediation_write"]


class TargetInfo(Model):
    instance: Identifier
    allowed_effects: list[Effect] = Field(min_length=1, max_length=4)
    id: Identifier
    name: str = Field(min_length=1, max_length=120)
    environment: Literal["local", "test", "staging", "production"]


class Connection(Model):
    base_url: str
    allowed_origins: list[str] = Field(min_length=1, max_length=8)
    # CIDRs a local/test/staging operator explicitly trusts, e.g. a Docker bridge.
    allowed_private_cidrs: list[str] = Field(default_factory=list, max_length=8)


class Budgets(Model):
    journey_seconds: float = Field(default=60, gt=0, le=600)
    tool_seconds: float = Field(default=12, gt=0, le=60)
    browser_calls: int = Field(default=60, ge=1, le=300)
    wait_polls: int = Field(default=20, ge=1, le=200)
    poll_seconds: float = Field(default=0.25, ge=0, le=5)
    evidence_bytes: int = Field(default=16_384, ge=256, le=262_144)


class AbsentMarker(Model):
    """The exact response that means "the entity does not exist".

    Without it a mistyped route's 404 would read as a missing record.
    """

    status: int = Field(ge=200, le=499)
    pointer: str
    equals: Scalar


class PendingWhen(Model):
    status: Literal[202, 425, 503]
    pointer: str = Field(min_length=1, max_length=256)
    equals: str | int | bool

    @model_validator(mode="after")
    def valid_marker(self) -> PendingWhen:
        if not self.pointer.startswith("/") or re.search(r"~(?![01])", self.pointer):
            raise ValueError("pending marker needs a JSON pointer")
        return self


class Visibility(Model):
    reads: int = Field(default=1, ge=1, le=4)
    seconds: float = Field(default=5, gt=0, le=15)
    delay: float = Field(default=0.1, ge=0.01, le=1)
    pending: list[Literal[202, 425, 503]] = Field(default_factory=list, max_length=3)
    pending_when: list[PendingWhen] = Field(default_factory=list, max_length=3)
    anchor: Literal["collection", "dispatch_lower_bound"] = "collection"

    @model_validator(mode="after")
    def pending_policy(self) -> Visibility:
        if self.pending_when and self.pending:
            raise ValueError("choose status-only or typed pending predicates")
        if len({m.status for m in self.pending_when}) != len(self.pending_when):
            raise ValueError("only one pending predicate per status")
        return self


class BoundSource(Model):
    identity: dict[str, str] = Field(default_factory=dict, max_length=16)
    fields: dict[str, Literal["integer", "string", "object", "array"]] = Field(
        default_factory=dict, max_length=64
    )


class RestSource(BoundSource):
    visibility: Visibility = Field(default_factory=Visibility)
    collection: str | None = None
    linked_id: str | None = None
    adapter: Literal["rest"]
    id: Identifier
    path: str
    absent: AbsentMarker | None = None
    bearer_env: EnvName | None = None


class SqliteSource(BoundSource):
    """Read-only single-row lookup. Identifiers are validated; no SQL is configurable."""

    adapter: Literal["sqlite"]
    id: Identifier
    database: str
    table: SqlName
    key_column: SqlName
    key: str
    columns: list[SqlName] = Field(min_length=1, max_length=20)


EvidenceSource = Annotated[RestSource | SqliteSource, Field(discriminator="adapter")]


class Health(Model):
    path: str
    pointer: str
    equals: Scalar
    seconds: float | None = Field(default=None, gt=0, le=60)


class WriteBoundary(Model):
    """Required proofs, never a grant. Version 1 implements the existing fixture only."""

    version: Literal["1"]
    instance: Literal["fixture", "operator_lifecycle"]
    rest: Literal["instance_header", "operator_lifecycle"]
    exchange: Literal["fixture_receipt", "typed_http"]


class HostedBoundary(Model):
    """One reviewed in-process ASGI generation. No authority is conveyed by this declaration."""

    version: Literal["2"]
    mode: Literal["operator_asgi"]
    media: Literal["application/json"]
    max_bytes: int = Field(ge=64, le=8192)
    business_key: SqlName
    accepted_ms: SqlName
    storage_source: Identifier


class ReviewedFileRemediation(Model):
    """Replace one workspace file with one pre-reviewed artifact from the profile directory."""

    operation: Literal["apply_reviewed_file"]
    id: Identifier
    target_file: str
    artifact: str
    expected_base_sha256: list[Sha256] = Field(min_length=1, max_length=8)
    applies_when_failed: list[Identifier] = Field(min_length=1)


class Policy(Model):
    version: Version = "1"
    # A literal, not a flag: there is no configuration that turns approval off.
    require_approval_for_every_write: Literal[True] = True
    approval_ttl_seconds: int = Field(default=1800, ge=1, le=86_400)


class ScenarioRef(Model):
    id: Identifier
    file: str


class Profile(Model):
    schema_version: Literal["3"]
    write_boundary: WriteBoundary | HostedBoundary | None = None
    target: TargetInfo
    connection: Connection
    budgets: Budgets = Field(default_factory=Budgets)
    workspace_env: EnvName | None = None
    evidence_sources: list[EvidenceSource] = Field(min_length=1, max_length=16)
    health: Health | None = None
    remediations: list[ReviewedFileRemediation] = Field(default_factory=list, max_length=8)
    policy: Policy = Field(default_factory=Policy)
    scenario_contracts: list[ScenarioRef] = Field(min_length=1, max_length=64)


# ---------------------------------------------------------------- scenario


class TemplateField(Model):
    name: Identifier
    type: Literal["string", "integer"]


class Locator(Model):
    """Exact accessible role plus either an exact name or a declared name template.

    There is no fuzzy, substring or keyword form. Zero or several matches abstain.
    """

    role: Identifier
    name: str | None = Field(default=None, min_length=1, max_length=200)
    template: str | None = Field(default=None, max_length=300)
    fields: list[TemplateField] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def one_form(self) -> Locator:
        if (self.name is None) == (self.template is None):
            raise ValueError("a locator needs exactly one of name or template")
        if self.template is not None:
            residue = PLACEHOLDER.sub("", self.template)
            if "{" in residue or "}" in residue or "}{" in self.template:
                raise ValueError("malformed or adjacent captures")
            holes = PLACEHOLDER.findall(self.template)
            if len(set(holes)) != len(holes) or not all(h.isidentifier() for h in holes):
                raise ValueError("template captures need unique identifiers")
            if holes != [f.name for f in self.fields] or not holes:
                raise ValueError("template placeholders must equal fields, in order")
        elif self.fields:
            raise ValueError("fields are only valid with a template")
        return self


class Step(Model):
    action: Literal["select", "fill", "click", "wait_for"]
    target: Locator
    value: str | None = Field(default=None, max_length=128)
    effect: Effect

    @property
    def side_effect(self) -> bool:
        return self.effect != "read_only"

    @model_validator(mode="after")
    def shape(self) -> Step:
        if (self.value is not None) != (self.action in ("select", "fill")):
            raise ValueError("value is required for select/fill and forbidden otherwise")
        if self.side_effect and self.action != "click":
            raise ValueError("only a click can declare a side effect")
        if self.action != "wait_for" and self.target.name is None:
            raise ValueError("interactions need an exact accessible name")
        return self


class UiField(Model):
    locator: Locator
    type: Literal["string", "integer"] = "string"  # ignored for templates


class ResponseExpectation(Model):
    id: Identifier
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    path: str


class ValueFrom(Model):
    evidence: str | None = None
    pointer: str | None = None
    run: Literal["correlation_id"] | None = None

    @model_validator(mode="after")
    def one_source(self) -> ValueFrom:
        if (self.run is None) == (self.evidence is None) or (self.evidence is None) != (self.pointer is None):
            raise ValueError("use either run, or evidence with pointer")
        return self


Op = Literal[
    "absent", "exists", "equals", "not_equals", "gt", "gte", "lt", "lte", "length_equals", "matches_schema"
]
NUMERIC_OPS = ("gt", "gte", "lt", "lte")


class Assertion(Model):
    id: Identifier
    evidence: str
    pointer: str = ""
    op: Op
    expected: Any = None
    expected_from: ValueFrom | None = None
    offset: int | float | None = None

    @model_validator(mode="after")
    def operands(self) -> Assertion:
        given = "expected" in self.model_fields_set
        if self.op in ("exists", "absent"):
            if given or self.expected_from:
                raise ValueError(f"{self.op} takes no expected value")
        elif given == (self.expected_from is not None):
            raise ValueError("give exactly one of expected or expected_from")
        if self.offset is not None and self.expected_from is None:
            raise ValueError("offset applies to expected_from only")
        if (
            self.op in NUMERIC_OPS
            and given
            and (isinstance(self.expected, bool) or not isinstance(self.expected, int | float))
        ):
            raise ValueError("numeric comparison needs a number")
        return self


class Correlation(Model):
    """How the runner's per-run identifier reaches the application."""

    query_param: Identifier | None = None
    # Otherwise a fill step uses the literal value "{correlation_id}".


class Link(Model):
    table: SqlName
    primary: SqlName
    foreign: SqlName
    fingerprint: SqlName


class Proof(Model):
    database: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]*[.]sqlite$")
    table: SqlName
    key: SqlName
    document: SqlName | None = None
    link: Link | None = None
    identity: dict[SqlName, str | int] = Field(min_length=1)
    invariants: dict[SqlName, str | int] = Field(min_length=1)


class Mutation(Model):
    path: str
    payload: dict[Identifier, str | int] = Field(min_length=1)
    key_header: Identifier | None = None
    proof: Proof
    identity_fields: dict[SqlName, Identifier] = Field(min_length=1)


class Scenario(Model):
    navigation_effect: Literal["read_only"]
    mutation: Mutation | None = None
    schema_version: Literal["3"]
    id: Identifier
    version: Version
    objective: str = Field(min_length=1, max_length=500)
    severity: Literal["low", "medium", "high", "critical"] = "high"
    inputs: dict[Identifier, InputValue] = Field(default_factory=dict)
    entry: str = "/"
    correlation: Correlation = Field(default_factory=Correlation)
    preconditions: list[Assertion] = Field(default_factory=list, max_length=16)
    steps: list[Step] = Field(min_length=0, max_length=40)
    ui_fields: dict[Identifier, UiField] = Field(default_factory=dict)
    responses: list[ResponseExpectation] = Field(default_factory=list, max_length=8)
    assertions: list[Assertion] = Field(min_length=1, max_length=40)

    @property
    def has_side_effect(self) -> bool:
        return any(s.side_effect for s in self.steps)


# ---------------------------------------------------------------- loading


@dataclass(frozen=True)
class Target:
    root: Path
    profile: Profile
    scenarios: dict[str, Scenario]
    sha256: str  # over the profile and every referenced contract

    profile_digest: str
    scenario_digests: dict[str, str]

    def scenario(self, scenario_id: str) -> Scenario:
        if scenario_id not in self.scenarios:
            raise ConfigError("unknown_scenario", f"{scenario_id!r} is not declared by this profile")
        return self.scenarios[scenario_id]


def inside(root: Path, relative: str) -> Path:
    """A regular, non-symlinked path below root. The file itself need not exist."""
    part = Path(relative)
    if part.anchor or ".." in part.parts or not part.parts:
        raise ConfigError("path_outside_root", f"{relative!r} must be a plain relative path")
    current = root
    for name in part.parts:
        current = current / name
        if current.is_symlink():
            raise ConfigError("symlink_refused", f"{relative!r} passes through a symlink")
    return current


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ConfigError("duplicate_key", f"key {key!r} appears twice")
        out[key] = value
    return out


def _read(path: Path, kind: str) -> tuple[dict[str, Any], bytes]:
    if not path.is_file():
        raise ConfigError("file_missing", f"{kind} file {path} does not exist")
    remaining(1)
    with path.open("rb") as stream:
        data = stream.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ConfigError("file_too_large", f"{path} exceeds {MAX_FILE_BYTES} bytes")
    try:
        doc = json.loads(data, object_pairs_hook=_unique)
    except ValueError as exc:
        raise ConfigError("invalid_json", f"{path}: {exc}") from exc
    if not isinstance(doc, dict):
        raise ConfigError("invalid_document", f"{path} must hold a JSON object")
    version = doc.get("schema_version")
    if version != SCHEMA_VERSION:
        raise ConfigError(
            "unsupported_schema_version",
            f"{path} uses schema {version!r}. Review v3 evidence and operation bindings",
        )
    return doc, data


def _validation_message(path: Path, exc: ValidationError) -> str:
    problems = [f"{'.'.join(str(p) for p in e['loc']) or '<document>'}: {e['msg']}" for e in exc.errors()[:8]]
    return f"{path.name}: " + "; ".join(problems)


def load(profile_path: Path | str) -> Target:
    path = Path(profile_path).resolve()
    doc, data = _read(path, "profile")
    try:
        profile = Profile.model_validate(doc)
    except ValidationError as exc:
        raise ConfigError("invalid_profile", _validation_message(path, exc)) from exc
    root = path.parent
    digest = hashlib.sha256(data)
    scenarios: dict[str, Scenario] = {}
    digests: dict[str, str] = {}
    for ref in profile.scenario_contracts:
        file = inside(root, ref.file)
        sdoc, sdata = _read(file, "scenario")
        try:
            scenario = Scenario.model_validate(sdoc)
        except ValidationError as exc:
            raise ConfigError("invalid_scenario", _validation_message(file, exc)) from exc
        if scenario.id != ref.id or ref.id in scenarios:
            raise ConfigError("scenario_identity", f"scenario {ref.id!r} is duplicated or misnamed")
        _cross_check(profile, scenario)
        scenarios[ref.id] = scenario
        digests[ref.id] = hashlib.sha256(sdata).hexdigest()
        digest.update(b"\0" + sdata)
    _check_remediations(profile, root, scenarios)
    return Target(root, profile, scenarios, digest.hexdigest(), hashlib.sha256(data).hexdigest(), digests)


def _require(condition: bool, code: str, message: str) -> None:
    if not condition:
        raise ConfigError(code, message)


def _placeholders(value: str, scenario: Scenario, where: str) -> None:
    for name in PLACEHOLDER.findall(value):
        ok = name == "correlation_id" or (name.startswith("input.") and name[6:] in scenario.inputs)
        _require(ok, "unknown_placeholder", f"{where}: {{{name}}} is not declared")
    _require(
        "{" not in PLACEHOLDER.sub("", value) and "}" not in PLACEHOLDER.sub("", value),
        "unknown_placeholder",
        f"{where}: unbalanced braces",
    )


def _path(value: str, where: str) -> None:
    ok = value.startswith("/") and not value.startswith("//") and "\\" not in value
    ok = ok and "#" not in value and ".." not in value.split("/")
    route, sep, query = value.partition("?")
    ok = ok and not re.search(r"[\s%]", value) and not set(route.split("/")) & {".", ".."}
    if sep:
        parts = query.split("&")
        keys = [p.partition("=")[0] for p in parts]
        _require(
            len(keys) == len(set(keys))
            and all(re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*=[^=&?]+", part) for part in parts),
            "invalid_query",
            where,
        )
    _require(ok, "invalid_path", f"{where} must be an absolute path on the target origin")


def _pointer(value: str, where: str) -> None:
    _require(not re.search(r"~(?![01])", value), "invalid_pointer", where)
    _require(value == "" or value.startswith("/"), "invalid_pointer", f"{where}: use a JSON Pointer")


def _local_refs_only(schema: Any) -> None:
    if isinstance(schema, dict):
        for key, value in schema.items():
            if key in ("$ref", "$dynamicRef"):
                _require(
                    isinstance(value, str) and value.startswith("#"),
                    "remote_schema_ref",
                    "JSON schemas may only reference themselves",
                )
            _local_refs_only(value)
    elif isinstance(schema, list):
        for item in schema:
            _local_refs_only(item)


def require_boundary(profile: Profile) -> None:
    boundary = profile.write_boundary
    if isinstance(boundary, HostedBoundary):
        return  # Service also requires a live, independently bound operator handle.
    if boundary is None:
        return  # Existing v3 files retain all mandatory fixture checks.
    _require(boundary.instance == "fixture", "unsupported_instance_proof", boundary.instance)
    _require(boundary.rest == "instance_header", "unsupported_rest_proof", boundary.rest)
    _require(boundary.exchange == "fixture_receipt", "unsupported_exchange_proof", boundary.exchange)


def _cross_check(profile: Profile, scenario: Scenario) -> None:
    require_boundary(profile)
    if isinstance(profile.write_boundary, HostedBoundary):
        _hosted(profile, scenario, profile.write_boundary)
    name = scenario.id
    sources = {s.id: s for s in profile.evidence_sources}
    _require(len(sources) == len(profile.evidence_sources), "duplicate_source", "evidence ids repeat")
    _require(not any(s == "ui" or ":" in s for s in sources), "reserved_source", "'ui' is a reserved id")
    responses = {r.id for r in scenario.responses}
    _require(len(responses) == len(scenario.responses), "duplicate_response", f"{name}: ids repeat")
    ids = [a.id for a in scenario.preconditions + scenario.assertions]
    _require(len(ids) == len(set(ids)), "duplicate_assertion", f"{name}: assertion ids repeat")
    _path(scenario.entry, f"{name}.entry")
    for response in scenario.responses:
        _path(response.path, f"{name}.responses.{response.id}")

    def known(ref: str, before_only: bool) -> bool:
        if ref.startswith("before:"):
            return ref[7:] in sources
        if before_only:
            return False
        if ref.startswith("response:"):
            return ref[9:] in responses
        return ref == "ui" or ref in sources

    for before_only, group in ((True, scenario.preconditions), (False, scenario.assertions)):
        for a in group:
            where = f"{name}.{a.id}"
            _require(known(a.evidence, before_only), "unknown_evidence", f"{where}: {a.evidence!r}")
            _pointer(a.pointer, where)
            if a.op == "absent":
                _require(
                    before_only and not a.pointer and scenario.mutation is not None,
                    "invalid_absence_check",
                    where,
                )
                lookup = sources[a.evidence[7:]]
                if isinstance(lookup, RestSource):
                    marker = lookup.absent
                    _require(
                        marker is not None
                        and marker.status == 404
                        and bool(marker.pointer)
                        and isinstance(marker.equals, str)
                        and bool(marker.equals)
                        and lookup.collection is None
                        and bool(PLACEHOLDER.search(lookup.path)),
                        "invalid_absence_check",
                        where,
                    )
                else:
                    _require(bool(PLACEHOLDER.fullmatch(lookup.key)), "invalid_absence_check", where)
            if a.expected_from and a.expected_from.evidence:
                ref = a.expected_from.evidence
                _require(known(ref, before_only), "unknown_evidence", f"{where}: {ref!r}")
                _pointer(a.expected_from.pointer or "", where)
            if a.evidence == "ui":
                field = a.pointer.split("/")[1] if a.pointer.startswith("/") else ""
                _require(field in scenario.ui_fields, "unknown_ui_field", f"{where}: {a.pointer!r}")
            if a.op == "matches_schema":
                _require(isinstance(a.expected, dict), "invalid_schema", f"{where}: schema object")
                _local_refs_only(a.expected)
                _check_schema(a.expected, where)

    if profile.health:
        _path(profile.health.path, "health")
        _pointer(profile.health.pointer, "health")
    for assertion in scenario.assertions:
        secondary = assertion.expected_from
        if secondary and secondary.evidence == "ui":
            secondary_field = (secondary.pointer or "").split("/")[1:2]
            _require(
                bool(secondary_field and secondary_field[0] in scenario.ui_fields), "unknown_ui_field", name
            )
    for index, step in enumerate(scenario.steps):
        if step.value is not None:
            _placeholders(step.value, scenario, f"{name}.steps.{index}")
    for source in profile.evidence_sources:
        template = source.path if isinstance(source, RestSource) else source.key
        used = {a.evidence.removeprefix("before:") for a in scenario.preconditions + scenario.assertions}
        used.update(
            a.expected_from.evidence.removeprefix("before:")
            for a in scenario.preconditions + scenario.assertions
            if a.expected_from and a.expected_from.evidence
        )
        if isinstance(source, RestSource) and source.absent:
            _pointer(source.absent.pointer, source.id)
        if source.id in used:
            _placeholders(template, scenario, f"source {source.id}")
        if isinstance(source, RestSource):
            _path(source.path, f"source {source.id}")

    independent = [a for a in scenario.assertions if a.evidence in sources]
    _require(
        bool(independent),
        "no_independent_evidence",
        f"{name}: at least one assertion must read a source other than the browser",
    )
    for check in scenario.preconditions:
        if check.expected_from and check.expected_from.evidence:
            other = sources[check.expected_from.evidence[7:]]
            template = other.path if isinstance(other, RestSource) else other.key
            _require("{correlation_id}" not in template, "correlated_precondition", name)
    for a in scenario.preconditions:
        if a.op == "absent":
            continue
        looked_up = sources[a.evidence[7:]]
        text = looked_up.path if isinstance(looked_up, RestSource) else looked_up.key
        _require(
            "{correlation_id}" not in text,
            "correlated_precondition",
            f"{name}.{a.id}: nothing can be correlated before the journey starts",
        )

    fills_key = any(s.value == "{correlation_id}" for s in scenario.steps)
    delivered = scenario.correlation.query_param is not None or fills_key
    if scenario.has_side_effect:
        _require(
            profile.target.environment != "production",
            "production_write_refused",
            f"{name}: side-effecting journeys are not permitted against production",
        )
        _require(delivered, "no_correlation", f"{name}: a write needs a delivered correlation id")

        def correlated(ref: str) -> bool:
            source = sources[ref]
            text = source.path if isinstance(source, RestSource) else source.key
            return "{correlation_id}" in text

        _require(
            any(correlated(a.evidence) for a in independent),
            "uncorrelated_write",
            f"{name}: a write needs an assertion on evidence looked up by correlation id",
        )
        _require(
            any(a.evidence.startswith("response:") for a in scenario.assertions),
            "unobserved_write",
            f"{name}: a write needs an asserted response, so a lost reply stays inconclusive",
        )
        first_write = next(i for i, s in enumerate(scenario.steps) if s.side_effect)
        if fills_key:
            filled = next(i for i, s in enumerate(scenario.steps) if s.value == "{correlation_id}")
            _require(filled < first_write, "late_correlation", f"{name}: fill the id before writing")

    permissions = set(profile.target.allowed_effects)
    if profile.target.environment == "production":
        _require(permissions == {"read_only"}, "production_write_refused", name)
    for rule in scenario.assertions:
        pairs = [(rule.evidence, rule.pointer)]
        if rule.expected_from and rule.expected_from.evidence:
            pairs.append((rule.expected_from.evidence, rule.expected_from.pointer or ""))
        for reference, pointer in pairs:
            if reference.startswith("response:"):
                _require(pointer in {"/count", "/status"}, "unsupported_response_field", name)
    _require("read_only" in permissions, "read_denied", name)
    if profile.remediations:
        _require("remediation_write" in permissions, "repair_denied", name)
    writes = [step for step in scenario.steps if step.side_effect]
    mutation = scenario.mutation
    if not writes:
        _require(not scenario.steps and mutation is None, "interactive_read_refused", name)
        _require(not scenario.responses and not scenario.ui_fields, "browser_required", name)
        _require(
            not profile.health and all(isinstance(s, SqliteSource) for s in sources.values()),
            "unsupported_observer",
            name,
        )
        _dependencies(profile, scenario, sources)
        return
    _require(len(writes) == 1, "multiple_writes", name)
    _require(writes[0].effect == "test_write" and "test_write" in permissions, "effect_denied", name)
    if mutation is None or not profile.workspace_env:
        raise ConfigError("missing_binding", "write needs payload, workspace and proof")
    _path(mutation.path, name)
    _require(
        len(scenario.responses) == 1
        and scenario.responses[0].method == "POST"
        and scenario.responses[0].path == mutation.path,
        "mutation_route",
        name,
    )
    _require(
        any(
            a.evidence.startswith("response:")
            and a.pointer == "/status"
            and a.op == "equals"
            and type(a.expected) is int
            and 200 <= a.expected < 300
            for a in scenario.assertions
        ),
        "status_required",
        name,
    )
    proof = mutation.proof
    _require(not (proof.link and proof.document), "unsupported_proof", name)
    _require(not set(proof.identity).intersection(proof.invariants), "conflicting_proof", name)
    _require(
        (mutation.key_header is not None) != ("{correlation_id}" in mutation.payload.values()),
        "key_binding",
        name,
    )
    for value in [*mutation.payload.values(), *proof.identity.values(), *proof.invariants.values()]:
        if isinstance(value, str):
            _placeholders(value, scenario, name)
    if proof.document:
        _require(proof.identity.get(proof.key) == "{correlation_id}", "key_binding", name)

    _dependencies(profile, scenario, sources)


def _hosted(p: Profile, s: Scenario, b: HostedBoundary) -> None:
    """Closed projection: echoed payload, fixed invariants and one server time in the same row."""
    m = s.mutation
    if not m or not s.steps:
        raise ConfigError("unsupported_hosted_contract", s.id)
    c = p.connection
    _require(
        p.target.environment == "local"
        and set(p.target.allowed_effects) == {"read_only", "test_write"}
        and re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}", c.base_url) is not None
        and c.allowed_origins == [c.base_url]
        and not c.allowed_private_cidrs
        and not p.remediations
        and not s.ui_fields
        and not m.key_header
        and not m.proof.document
        and not m.proof.link
        and b.max_bytes <= p.budgets.evidence_bytes
        and all(re.fullmatch(r"/[A-Za-z0-9_/-]*", path) for path in (s.entry, m.path))
        and s.entry != m.path
        and s.steps[-1].side_effect
        and s.steps[-1].target.role == "button"
        and all(
            (step.action, step.target.role) in {("fill", "textbox"), ("select", "combobox")}
            for step in s.steps[:-1]
        )
        and len(s.steps) + 2 <= p.budgets.browser_calls
        and (not p.health or p.health.seconds is not None),
        "unsupported_hosted_contract",
        s.id,
    )
    proof = m.proof
    columns = set(m.payload) | set(proof.invariants) | {b.accepted_ms}
    _require(
        m.payload.get(proof.key) == "{correlation_id}"
        and b.business_key in proof.identity
        and isinstance(proof.identity[b.business_key], str)
        and all(k == v for k, v in m.identity_fields.items())
        and len(columns) == len(m.payload) + len(proof.invariants) + 1
        and len(columns) <= 20
        and all(
            (isinstance(v, str) and len(v) <= 256) or (type(v) is int and abs(v) < 2**53)
            for v in [*m.payload.values(), *proof.invariants.values()]
        )
        and len([a for a in s.assertions if a.evidence.startswith("response:") and a.pointer == "/status"])
        == 1,
        "invalid_exchange_projection",
        s.id,
    )
    sql = [src for src in p.evidence_sources if isinstance(src, SqliteSource)]
    _require(
        len(sql) == 1
        and sql[0].id == b.storage_source
        and sql[0].table == proof.table
        and sql[0].key_column == proof.key
        and sql[0].key == "{correlation_id}"
        and set(sql[0].columns) == columns
        and sql[0].fields.get("/" + b.accepted_ms) == "integer"
        and any(a.evidence == b.storage_source for a in s.assertions)
        and any(a.op == "absent" and a.evidence == "before:" + b.storage_source for a in s.preconditions),
        "unbound_exchange_storage",
        s.id,
    )
    for src in p.evidence_sources:
        if isinstance(src, RestSource):
            bindings = set(src.identity.values())
            _require(
                not src.bearer_env
                and not src.collection
                and not src.visibility.pending
                and "payload." + b.business_key in bindings
                and ("key" in bindings or "payload." + proof.key in bindings)
                and src.visibility.anchor == "dispatch_lower_bound"
                and any(
                    a.evidence == src.id
                    and a.op == "gte"
                    and a.offset is None
                    and a.expected_from
                    and a.expected_from.evidence == b.storage_source
                    and a.expected_from.pointer == "/" + b.accepted_ms
                    for a in s.assertions
                ),
                "unbound_exchange_source",
                src.id,
            )


def _dependencies(profile: Profile, scenario: Scenario, sources: dict[str, EvidenceSource]) -> None:
    name = scenario.id
    mutation = scenario.mutation
    if profile.health:
        _require(
            not PLACEHOLDER.search(profile.health.path)
            and "{" not in profile.health.path
            and "}" not in profile.health.path
            and profile.health.equals is not None,
            "invalid_health",
            name,
        )
    key = scenario.correlation.query_param
    names = {x.partition("=")[0] for x in scenario.entry.partition("?")[2].split("&")}
    _require(key not in names and not re.search(r"[{}]", scenario.entry), "invalid_query", name)
    if mutation:
        proof = mutation.proof
        _require(not re.search(r"[?{}]", mutation.path), "mutation_route", name)
        _require(
            len(set(mutation.identity_fields.values())) == len(mutation.identity_fields)
            and set(mutation.identity_fields) == set(proof.identity)
            and all(
                v in mutation.payload and mutation.payload[v] == proof.identity[k]
                for k, v in mutation.identity_fields.items()
            )
            and set(mutation.identity_fields.values())
            == {k for k, v in mutation.payload.items() if v != "{correlation_id}" or proof.document},
            "payload_identity",
            name,
        )
        _require(
            mutation.key_header is not None or list(mutation.payload.values()).count("{correlation_id}") == 1,
            "key_binding",
            name,
        )
    edges: dict[tuple[str, str], set[tuple[str, str]]] = {}
    used: set[str] = set()

    def kind(ref: str, pointer: str, *, absence: bool = False) -> str:
        if ref.startswith("response:"):
            return "integer"
        if ref == "ui":
            parts = pointer.split("/")[1:]
            field = scenario.ui_fields[parts[0]]
            if field.locator.template:
                for capture in field.locator.fields:
                    if parts[1:] == [capture.name]:
                        return capture.type
                raise ConfigError("unknown_capture", name)
            _require(len(parts) == 1, "unknown_capture", name)
            return field.type
        source = sources[ref.removeprefix("before:")]
        used.add(source.id)
        template = source.path if isinstance(source, RestSource) else source.key
        if isinstance(source, RestSource) and source.visibility.anchor == "dispatch_lower_bound":
            _require(mutation is not None and not ref.startswith("before:"), "invalid_anchor", name)
        if ref.startswith("before:") and not absence:
            _require(
                "{correlation_id}" not in template and "key" not in source.identity.values(),
                "correlated_precondition",
                name,
            )
        if isinstance(source, SqliteSource):
            _require(pointer == "" or pointer in {"/" + c for c in source.columns}, "unknown_column", name)
        if pointer == "":
            return "object"
        _require(
            pointer in source.fields or (not mutation and not source.fields), "unknown_source_field", name
        )
        return source.fields.get(pointer, "unknown")

    for a in scenario.preconditions + scenario.assertions:
        left = (a.evidence, a.pointer)
        actual = kind(*left, absence=a.op == "absent")
        dep = a.expected_from
        if dep and dep.evidence:
            right = (dep.evidence, dep.pointer or "")
            edges.setdefault(left, set()).add(right)
            expected = kind(*right)
        elif dep:
            expected = "string"
        else:
            expected = (
                "integer" if type(a.expected) is int else "string" if isinstance(a.expected, str) else "other"
            )
        if a.offset is not None or a.op in NUMERIC_OPS:
            _require(
                expected == actual == "integer" and (a.offset is None or type(a.offset) is int),
                "invalid_offset",
                name,
            )
        if a.op == "length_equals":
            _require(
                actual == "array" and expected == "integer" and (dep is not None or a.expected >= 0),
                "invalid_length",
                name,
            )
        if a.op in {"equals", "not_equals"}:
            _require(actual == "unknown" or actual == expected, "incompatible_reference", name)
    while edges:
        leaves = {node for node, refs in edges.items() if not refs.intersection(edges)}
        _require(bool(leaves), "dependency_cycle", name)
        for node in leaves:
            del edges[node]
    if mutation and mutation.proof.link:
        _require(
            any(
                isinstance(sources[sid], RestSource) and getattr(sources[sid], "linked_id", None)
                for sid in used
            ),
            "missing_link",
            name,
        )
    for sid in used:
        source = sources[sid]
        for ptr in [*source.identity, *source.fields]:
            _pointer(ptr, sid)
            _require(bool(ptr), "invalid_pointer", sid)
        if isinstance(source, SqliteSource):
            _require(
                all(p in {"/" + col for col in source.columns} for p in source.fields), "unknown_column", sid
            )
            _require(len(source.columns) == len(set(source.columns)), "duplicate_column", sid)
            if mutation:
                _require(source.database == mutation.proof.database, "storage_mismatch", sid)
        else:
            if source.absent:
                _require(
                    source.absent.status in {200, 404, 410}
                    and source.absent.status not in source.visibility.pending
                    and source.absent.equals is not None,
                    "invalid_absence",
                    sid,
                )
            if source.collection is not None:
                _pointer(source.collection, sid)
                _require(
                    source.fields.get(source.collection) == "array"
                    and any(
                        a.evidence == sid
                        and a.pointer == source.collection
                        and a.op == "length_equals"
                        and a.expected == 1
                        for a in scenario.assertions
                    ),
                    "missing_uniqueness",
                    sid,
                )
            if source.linked_id is not None:
                _pointer(source.linked_id, sid)
                _require(
                    bool(mutation and mutation.proof.link and source.linked_id in source.fields),
                    "invalid_link",
                    sid,
                )
        if mutation:
            template = source.path if isinstance(source, RestSource) else source.key
            linked = isinstance(source, RestSource) and source.linked_id is not None
            _require(
                bool(source.identity)
                and (("{correlation_id}" in template) == ("key" in source.identity.values() or linked)),
                "missing_identity",
                sid,
            )
            for ptr, binding in source.identity.items():
                field = binding.removeprefix("payload.")
                _require(
                    binding == "key" or (binding.startswith("payload.") and field in mutation.payload),
                    "unknown_identity",
                    sid,
                )
                value = mutation.payload.get(field, "")
                prefix = (
                    source.collection + "/0" if isinstance(source, RestSource) and source.collection else ""
                )
                _require(
                    source.fields.get(prefix + ptr) == ("integer" if type(value) is int else "string"),
                    "identity_type",
                    sid,
                )
            for hole in PLACEHOLDER.findall(template):
                if hole != "correlation_id":
                    _require(
                        any(
                            v == "{" + hole + "}" and "payload." + k in source.identity.values()
                            for k, v in mutation.payload.items()
                        ),
                        "missing_identity",
                        sid,
                    )


def _check_schema(schema: dict[str, Any], where: str) -> None:
    from jsonschema import Draft202012Validator
    from jsonschema.exceptions import SchemaError

    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise ConfigError("invalid_schema", f"{where}: {exc.message[:120]}") from exc


def _check_remediations(profile: Profile, root: Path, scenarios: dict[str, Scenario]) -> None:
    if not profile.remediations:
        return
    _require(
        profile.target.environment != "production",
        "production_write_refused",
        "remediations are not permitted against production",
    )
    _require(profile.workspace_env is not None, "no_workspace", "remediations need workspace_env")
    declared = {a.id for s in scenarios.values() for a in s.assertions}
    seen: set[str] = set()
    for item in profile.remediations:
        _require(item.id not in seen, "duplicate_remediation", item.id)
        seen.add(item.id)
        _require(inside(root, item.artifact).is_file(), "artifact_missing", item.artifact)
        part = Path(item.target_file)
        _require(
            not part.anchor and ".." not in part.parts and bool(part.parts),
            "path_outside_root",
            f"{item.target_file!r} must be relative to the workspace",
        )
        unknown = set(item.applies_when_failed) - declared
        _require(not unknown, "unknown_assertion", f"{item.id}: {sorted(unknown)}")


def json_schemas() -> dict[str, Any]:
    return {"profile": Profile.model_json_schema(), "scenario": Scenario.model_json_schema()}
