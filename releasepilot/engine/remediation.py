"""Bounded remediation capabilities. There is no command, shell or free-form write here."""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import stat
import tempfile
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from filelock import FileLock, Timeout
from pydantic import BaseModel, ConfigDict

from ..files import atomic
from .budget import remaining
from .errors import ConfigError, PreconditionFailed, Refused
from .journey import workspace_of
from .permissions import digest, storage
from .spec import ReviewedFileRemediation, Target, inside, load

MAX_ARTIFACT_BYTES = 65_536


class Plan(BaseModel):
    """Everything an approval is bound to, including the address of the private review."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    remediation_id: str
    operation: str
    arguments: dict[str, str]
    base_revision: str
    artifact_sha256: str
    preconditions: list[str]
    review_sha256: str
    profile_name: str = ""
    resource: str
    original_file: str
    contract: str
    expires: float = 0
    run_id: str = ""
    approval_id: str = ""
    scenario: str = ""
    storage_id: str = ""
    business_id: str = ""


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


def _file_id(path: Path) -> str:
    st = path.lstat()
    return digest([st.st_dev, st.st_ino, st.st_ctime_ns, stat.S_IMODE(st.st_mode)])


def _resource(target: Target, root: Path, relative: str) -> str:
    st = root.stat()
    return digest(
        [
            target.profile.target.model_dump(),
            target.profile.policy.model_dump(),
            target.sha256,
            str(target.root.resolve()),
            str(root.resolve()),
            st.st_dev,
            st.st_ino,
            relative,
        ]
    )


def _replace(path: Path, data: bytes, authorize: Callable[[], str]) -> str:
    mode = stat.S_IMODE(path.lstat().st_mode)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=".rp-")
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(name, mode)
        dispatched = authorize()
        os.replace(name, path)  # replaces a swapped-in link rather than following it
    finally:
        Path(name).unlink(missing_ok=True)
    return dispatched


def review_text(directory: Path, address: str) -> str:
    root = directory / "reviews"
    if not re.fullmatch("[0-9a-f]{64}", address):
        raise PreconditionFailed("binding_missing", "no private review")
    path = root / (address + ".diff")
    try:
        info = path.lstat()
        if (
            root.is_symlink()
            or not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_size > 2_000_000
        ):
            raise ValueError
        if os.name == "posix" and (info.st_mode | root.stat().st_mode) & 0o077:
            raise ValueError
        data = path.read_bytes()
        if _sha(data) != address:
            raise ValueError
        return data.decode()
    except (ValueError, OSError) as exc:
        raise PreconditionFailed("review_unavailable", "missing, unsafe or altered private review") from exc


def _review(directory: Path, diff: str, current: bytes, artifact: bytes) -> str:
    root = directory / "reviews"
    try:
        root.mkdir(mode=0o700, exist_ok=True)
        if root.is_symlink() or (os.name == "posix" and root.stat().st_mode & 0o077):
            raise OSError
        # The escaped full text also distinguishes missing final newlines and control bytes.
        text = diff + "\n" + json.dumps({"base": current.decode(), "replacement": artifact.decode()}) + "\n"
        address = _sha(text.encode())
        dest = root / (address + ".diff")
        if not dest.exists():
            atomic(dest, text)
        review_text(directory, address)
        return address
    except (OSError, UnicodeError) as exc:
        raise PreconditionFailed("review_unavailable", "cannot create private review") from exc


class ReviewedFile:
    """Atomically replace one declared workspace file with one pre-reviewed artifact."""

    operation = "apply_reviewed_file"

    def __init__(self, lock_directory: Path, guard: Callable[[Plan], None] | None = None) -> None:
        self.guard = guard
        self.lock_directory = lock_directory

    def _workspace(self, target: Target, environ: Mapping[str, str]) -> Path:
        workspace = workspace_of(target, environ)
        if workspace is None:
            raise Refused("workspace_not_configured", "the workspace variable names no directory")
        return workspace

    def _scope(self, target: Target, workspace: Path, plan: Plan, environ: Mapping[str, str]) -> None:
        try:
            current = load(target.root / plan.profile_name) if plan.run_id else target
            if (
                current.sha256 != plan.contract
                or _resource(current, workspace, plan.arguments["target_file"]) != plan.resource
            ):
                raise PreconditionFailed("target_changed", "unrecognized repair workspace or contract")
            if (
                plan.scenario
                and storage(current, current.scenario(plan.scenario), environ)[1] != plan.storage_id
            ):
                raise PreconditionFailed("storage_changed", "unrecognized business storage")
            if _sha(_read(current.root, plan.arguments["artifact"])) != plan.artifact_sha256:
                raise PreconditionFailed("artifact_changed", "reviewed bytes changed")
        except (OSError, ConfigError) as exc:
            raise PreconditionFailed("target_changed", "cannot verify approved instance") from exc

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
            review_sha256=_review(self.lock_directory, diff, current, artifact),
            resource=_resource(target, workspace, declared.target_file),
            contract=target.sha256,
            original_file=_file_id(inside(workspace, declared.target_file)),
        )

    def check(self, target: Target, plan: Plan, environ: Mapping[str, str]) -> None:
        workspace = self._workspace(target, environ)
        self._scope(target, workspace, plan, environ)
        review_text(self.lock_directory, plan.review_sha256)
        if _sha(_read(workspace, plan.arguments["target_file"])) != plan.base_revision:
            raise PreconditionFailed("base_changed", "the file changed after the proposal")
        if _file_id(inside(workspace, plan.arguments["target_file"])) != plan.original_file:
            raise PreconditionFailed("resource_changed", "the approved file identity changed")
        if _sha(_read(target.root, plan.arguments["artifact"])) != plan.artifact_sha256:
            raise PreconditionFailed("artifact_changed", "the artifact changed after the proposal")

    def execute(self, target: Target, plan: Plan, environ: Mapping[str, str]) -> dict[str, str]:
        workspace = self._workspace(target, environ)
        name = _sha(str(workspace).encode())[:24]
        lock = FileLock(str(self.lock_directory / f"workspace-{name}.lock"))
        try:
            lock.acquire(timeout=remaining(5))
        except Timeout as exc:
            raise PreconditionFailed("workspace_busy", "another operation holds the workspace") from exc
        try:
            self.check(target, plan, environ)
            artifact = _read(target.root, plan.arguments["artifact"])
            if _sha(artifact) != plan.artifact_sha256:  # the bytes written are the bytes approved
                raise PreconditionFailed("artifact_changed", "artifact changed during execution")
            path = inside(workspace, plan.arguments["target_file"])

            def authorize() -> str:
                if not self.guard:
                    raise PreconditionFailed("claim_required", "service claim required")
                self.guard(plan)
                self.check(target, plan, environ)
                if self._workspace(target, environ) != workspace or not plan.run_id or not plan.approval_id:
                    raise PreconditionFailed("resource_changed", "no bound repair")
                remaining(1)
                clock = time.time()
                if clock >= plan.expires:
                    raise PreconditionFailed("approval_expired", "expired before file dispatch")
                return datetime.fromtimestamp(clock, UTC).isoformat()

            dispatched = _replace(path, artifact, authorize)
            try:
                self._scope(target, workspace, plan, environ)
                after = _sha(_read(workspace, plan.arguments["target_file"]))
            except Refused as exc:
                raise RuntimeError("postimage cannot be attributed") from exc
        finally:
            lock.release()
        if after != plan.artifact_sha256:
            raise RuntimeError("read-back does not match the artifact")
        return {"before_sha256": plan.base_revision, "after_sha256": after, "dispatched_at": dispatched}

    def observe(self, target: Target, plan: Plan, environ: Mapping[str, str]) -> str:
        """Read-only reconciliation. It describes the file now, not who wrote it."""
        try:
            workspace = self._workspace(target, environ)
            self._scope(target, workspace, plan, environ)
            current = _sha(_read(workspace, plan.arguments["target_file"]))
            if (
                current == plan.base_revision
                and _file_id(inside(workspace, plan.arguments["target_file"])) != plan.original_file
            ):
                return "other"
        except (Refused, ConfigError, OSError):
            return "unreadable"
        if current == plan.artifact_sha256:
            return "artifact"
        return "base" if current == plan.base_revision else "other"
