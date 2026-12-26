"""Versioned target profiles and scenario contracts (schema_version "2").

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

from .errors import ConfigError

SCHEMA_VERSION = "2"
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
    model_config = ConfigDict(extra="forbid", frozen=True)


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


class RestSource(Model):
    adapter: Literal["rest"]
    id: Identifier
    path: str
    absent: AbsentMarker | None = None
    bearer_env: EnvName | None = None


class SqliteSource(Model):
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
    schema_version: Literal["2"]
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


Op = Literal["exists", "equals", "not_equals", "gt", "gte", "lt", "lte", "length_equals", "matches_schema"]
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
        if self.op == "exists":
            if given or self.expected_from:
                raise ValueError("exists takes no expected value")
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


class Scenario(Model):
    navigation_effect: Literal["read_only"]
    mutation: Mutation | None = None
    schema_version: Literal["2"]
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
    data = path.read_bytes()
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
            f"{path} uses schema {version!r}. Migrate to v2 with instance, effects and proof bindings",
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


def _cross_check(profile: Profile, scenario: Scenario) -> None:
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
