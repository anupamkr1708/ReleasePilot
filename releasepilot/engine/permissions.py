"""Operator permissions for a single controlled instance. No browser or service imports."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from .errors import Refused
from .evidence import render
from .spec import Scenario, Target, inside


def digest(value: Any) -> str:
    data = json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def storage(target: Target, scenario: Scenario, environ: Mapping[str, str]) -> tuple[Path, str]:
    raw = environ.get(target.profile.workspace_env or "", "")
    root = Path(raw)
    if not root.is_absolute() or not root.is_dir() or root.resolve() != root:
        raise Refused("workspace_not_configured", "an isolated absolute workspace is required")
    names = (
        [scenario.mutation.proof.database]
        if scenario.mutation
        else sorted({getattr(s, "database", "") for s in target.profile.evidence_sources})
    )
    stat = root.stat()
    identities = [(str(root), stat.st_dev, stat.st_ino)]
    for name in names:
        path = inside(root, name)
        if not path.is_file() or path.stat().st_nlink != 1:
            raise Refused("storage_unavailable", "a private existing database is required")
        info = path.stat()
        identities.append((name, info.st_dev, info.st_ino))
    return root, digest(identities)


def arguments(scenario: Scenario, key: str, fields: dict[str, str | int]) -> dict[str, str | int]:
    values = {"correlation_id": key, **{f"input.{k}": v for k, v in scenario.inputs.items()}}
    return {k: render(v, values) if isinstance(v, str) else v for k, v in fields.items()}


class Grant(BaseModel):
    """A trusted operator reserves one identity. Only the local journal can bind it."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    grant_id: str
    operation_id: str
    key: str
    scope: str
    target: str
    instance: str
    workspace: str
    environment: str
    contract: str
    profile_digest: str
    scenario: str
    scenario_digest: str
    policy: str
    effect: Literal["test_write", "read_only"]
    step: int
    payload_digest: str
    invariants: str
    expires: float
    budget: Literal[1] = 1

    @classmethod
    def issue(cls, target: Target, scenario: Scenario, environ: Mapping[str, str], ttl: float) -> Grant:
        if not 0 < ttl <= 600:
            raise Refused("grant_duration", "grant duration must be in (0, 600] seconds")
        key = "rp_" + uuid.uuid4().hex
        return cls.compile(
            target, scenario, environ, str(uuid.uuid4()), str(uuid.uuid4()), key, time.time() + ttl
        )

    @classmethod
    def compile(
        cls,
        target: Target,
        scenario: Scenario,
        environ: Mapping[str, str],
        grant_id: str,
        operation_id: str,
        key: str,
        expires: float,
    ) -> Grant:
        info = target.profile.target
        _, workspace = storage(target, scenario, environ)
        mutation = scenario.mutation
        if mutation and info.environment not in ("local", "staging"):
            raise Refused("unsupported_session", "only a controlled disposable session can write")
        route = mutation.path if mutation else ""
        payload = arguments(scenario, key, mutation.payload) if mutation else {}
        return cls(
            grant_id=grant_id,
            operation_id=operation_id,
            key=key,
            scope=digest([info.id, info.instance, workspace, route]),
            target=info.id,
            instance=info.instance,
            workspace=workspace,
            environment=info.environment,
            contract=target.sha256,
            profile_digest=target.profile_digest,
            scenario=scenario.id,
            scenario_digest=target.scenario_digests[scenario.id],
            policy=target.profile.policy.version,
            effect="test_write" if mutation else "read_only",
            step=next((i for i, s in enumerate(scenario.steps) if s.side_effect), -1),
            payload_digest=digest(payload),
            invariants=digest([a.model_dump() for a in scenario.assertions]),
            expires=expires,
        )

    def validate_binding(self, target: Target, scenario: Scenario, environ: Mapping[str, str]) -> None:
        actual = self.compile(
            target, scenario, environ, self.grant_id, self.operation_id, self.key, self.expires
        )
        if actual != self:
            raise Refused("binding_changed", "the grant does not cover this contract and instance")

    def check_time(self) -> None:
        if time.time() >= self.expires:
            raise Refused("grant_expired", "the test permission has expired")
