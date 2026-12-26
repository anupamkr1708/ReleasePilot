"""Bounded remediation capabilities. There is no command, shell or free-form write here."""

from __future__ import annotations

import difflib
import hashlib
import os
import stat
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol

from filelock import FileLock, Timeout
from pydantic import BaseModel, ConfigDict

from .errors import ConfigError, PreconditionFailed, Refused
from .journey import workspace_of
from .spec import ReviewedFileRemediation, Target, inside

MAX_ARTIFACT_BYTES = 65_536


class Plan(BaseModel):
    """Everything an approval is bound to, plus the dry-run text the operator reads."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    remediation_id: str
    operation: str
    arguments: dict[str, str]
    base_revision: str
    artifact_sha256: str
    preconditions: list[str]
    dry_run: str


class RemediationAdapter(Protocol):
    operation: str

    def plan(self, target: Target, declared: Any, environ: Mapping[str, str]) -> Plan: ...
    def check(self, target: Target, plan: Plan, environ: Mapping[str, str]) -> None: ...
    def execute(self, target: Target, plan: Plan, environ: Mapping[str, str]) -> dict[str, str]: ...
    def observe(self, target: Target, plan: Plan, environ: Mapping[str, str]) -> str: ...


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read(root: Path, relative: str) -> bytes:
    try:
        path = inside(root, relative)
        info = path.lstat()
    except ConfigError as exc:
        raise PreconditionFailed(exc.code, exc.message) from exc
    except OSError as exc:
        raise PreconditionFailed("file_missing", f"{relative} is not readable") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise PreconditionFailed("not_a_plain_file", f"{relative} must be one regular file")
    if info.st_size > MAX_ARTIFACT_BYTES:
        raise PreconditionFailed("file_too_large", relative)
    return path.read_bytes()


def _replace(path: Path, data: bytes) -> None:
    mode = stat.S_IMODE(path.lstat().st_mode)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=".rp-")
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(name, mode)
        os.replace(name, path)  # replaces a swapped-in link rather than following it
    finally:
        Path(name).unlink(missing_ok=True)


class ReviewedFile:
    """Atomically replace one declared workspace file with one pre-reviewed artifact."""

    operation = "apply_reviewed_file"

    def __init__(self, lock_directory: Path) -> None:
        self.lock_directory = lock_directory

    def _workspace(self, target: Target, environ: Mapping[str, str]) -> Path:
        workspace = workspace_of(target, environ)
        if workspace is None:
            raise Refused("workspace_not_configured", "the workspace variable names no directory")
        return workspace

    def plan(self, target: Target, declared: ReviewedFileRemediation, environ: Mapping[str, str]) -> Plan:
        workspace = self._workspace(target, environ)
        current = _read(workspace, declared.target_file)
        artifact = _read(target.root, declared.artifact)
        base, wanted = _sha(current), _sha(artifact)
        if base == wanted:
            raise Refused("already_applied", "the file already equals the reviewed artifact")
        if base not in declared.expected_base_sha256:
            raise Refused("base_revision_not_reviewed", "the current file is not a reviewed base")
        diff = "".join(
            difflib.unified_diff(
                current.decode("utf-8", "replace").splitlines(True),
                artifact.decode("utf-8", "replace").splitlines(True),
                f"current/{declared.target_file}",
                f"reviewed/{declared.target_file}",
            )
        )
        return Plan(
            remediation_id=declared.id,
            operation=self.operation,
            arguments={"target_file": declared.target_file, "artifact": declared.artifact},
            base_revision=base,
            artifact_sha256=wanted,
            preconditions=[
                "current file sha256 equals base_revision",
                "artifact sha256 equals artifact_sha256",
            ],
            dry_run=diff,
        )

    def check(self, target: Target, plan: Plan, environ: Mapping[str, str]) -> None:
        workspace = self._workspace(target, environ)
        if _sha(_read(workspace, plan.arguments["target_file"])) != plan.base_revision:
            raise PreconditionFailed("base_changed", "the file changed after the proposal")
        if _sha(_read(target.root, plan.arguments["artifact"])) != plan.artifact_sha256:
            raise PreconditionFailed("artifact_changed", "the artifact changed after the proposal")

    def execute(self, target: Target, plan: Plan, environ: Mapping[str, str]) -> dict[str, str]:
        workspace = self._workspace(target, environ)
        name = _sha(str(workspace).encode())[:24]
        lock = FileLock(str(self.lock_directory / f"workspace-{name}.lock"))
        try:
            lock.acquire(timeout=5)
        except Timeout as exc:
            raise PreconditionFailed("workspace_busy", "another operation holds the workspace") from exc
        try:
            self.check(target, plan, environ)
            artifact = _read(target.root, plan.arguments["artifact"])
            if _sha(artifact) != plan.artifact_sha256:  # the bytes written are the bytes approved
                raise PreconditionFailed("artifact_changed", "artifact changed during execution")
            path = inside(workspace, plan.arguments["target_file"])
            _replace(path, artifact)
            after = _sha(path.read_bytes())
        finally:
            lock.release()
        if after != plan.artifact_sha256:
            raise RuntimeError("read-back does not match the artifact")
        return {"before_sha256": plan.base_revision, "after_sha256": after}

    def observe(self, target: Target, plan: Plan, environ: Mapping[str, str]) -> str:
        """Read-only reconciliation. It describes the file now, not who wrote it."""
        try:
            workspace = self._workspace(target, environ)
            current = _sha(_read(workspace, plan.arguments["target_file"]))
        except Refused:
            return "unreadable"
        if current == plan.artifact_sha256:
            return "artifact"
        return "base" if current == plan.base_revision else "other"
