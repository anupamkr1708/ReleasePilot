"""verify -> propose -> approve -> execute -> verify recovery, over one state machine."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NoReturn

from filelock import FileLock, Timeout

from .. import outcomes
from . import report as reports
from .browser import Browser, PlaywrightBrowser
from .errors import ConfigError, EngineError, PreconditionFailed, Refused
from .evidence import now
from .journey import Journey
from .netpolicy import Resolver, system_resolver
from .remediation import Plan, RemediationAdapter, ReviewedFile
from .spec import Target, load
from .store import Store

ACTION_OUTCOME = {
    "succeeded": outcomes.SUCCEEDED,
    "unconfirmed": outcomes.UNCONFIRMED,
    "not_executed": outcomes.NOT_EXECUTED,
}


def canonical_digest(body: dict[str, Any]) -> str:
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode()).hexdigest()


class Service:
    def __init__(
        self,
        state: Path,
        *,
        browser: Browser | None = None,
        resolver: Resolver = system_resolver,
        environ: Mapping[str, str] = os.environ,
    ) -> None:
        self.store = Store(state)
        self.browser = browser or PlaywrightBrowser()
        self.resolver = resolver
        self.environ = environ
        reviewed = ReviewedFile(state)
        self.adapters: dict[str, RemediationAdapter] = {reviewed.operation: reviewed}

    def _lock(self, run_id: str) -> FileLock:
        if str(uuid.UUID(run_id)) != run_id:
            raise Refused("malformed_run_id", "expected a canonical run UUID")
        return FileLock(str(self.store.directory / f"run-{run_id}.lock"), timeout=1)

    async def _journey(self, target: Target, scenario_id: str, run_id: str) -> dict[str, Any]:
        journey = Journey(
            target,
            target.scenario(scenario_id),
            run_id,
            browser=self.browser,
            resolver=self.resolver,
            environ=self.environ,
        )
        return await journey.run()

    # -- verify and propose ------------------------------------------------

    def _propose(
        self, target: Target, run_id: str, result: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str | None]:
        """A proposal only when exactly one declared capability covers every failure."""
        if result["verdict"] not in ("functional_regression", "failed_request"):
            return None, "verdict_not_actionable"
        failed = {a["id"] for a in result["assertions"] if a["result"] == "failed"}
        matching = [r for r in target.profile.remediations if failed <= set(r.applies_when_failed)]
        if len(matching) != 1:
            return None, "no_declared_capability" if not matching else "ambiguous_capability"
        declared = matching[0]
        try:
            plan = self.adapters[declared.operation].plan(target, declared, self.environ)
        except Refused as exc:
            return None, exc.code
        profile = target.profile
        body = {
            "approval_id": str(uuid.uuid4()),
            "run_id": run_id,
            "target_id": profile.target.id,
            "environment": profile.target.environment,
            "operation": plan.operation,
            "plan": plan.model_dump(),
            "policy_version": profile.policy.version,
            "contract_sha256": target.sha256,
            "expires_at": time.time() + profile.policy.approval_ttl_seconds,
        }
        return {"body": body, "digest": canonical_digest(body)}, None

    async def verify(self, profile_path: Path | str, scenario_id: str) -> dict[str, Any]:
        path = Path(profile_path).resolve()
        target = load(path)
        scenario = target.scenario(scenario_id)
        run_id, started = str(uuid.uuid4()), now()
        result = await self._journey(target, scenario_id, run_id)
        operation, unavailable = self._propose(target, run_id, result)
        if operation and result["incident"]:
            result["incident"]["actionable"] = True
        record = {
            "run_id": run_id,
            "started": started,
            "finished": now(),
            "target": {**target.profile.target.model_dump()},
            "scenario": {"id": scenario.id, "version": scenario.version, "objective": scenario.objective},
            "contract_sha256": target.sha256,
            "proposal_unavailable": unavailable if result["verdict"] != "pass" else None,
            **result,
        }
        self.store.create_run(record, path, operation)
        return self.report(run_id)

    # -- decisions ---------------------------------------------------------

    def _operation(self, run_id: str) -> dict[str, Any]:
        operation = self.store.operation(run_id)
        if operation is None:
            self.store.run(run_id)
            raise Refused("no_proposal", "this run has no proposed operation")
        return operation

    def approve(self, run_id: str, digest: str, operator: str) -> dict[str, Any]:
        """The operator repeats the digest of what they reviewed."""
        with self._lock(run_id):
            operation = self._operation(run_id)
            if digest != operation["digest"]:
                raise Refused("digest_mismatch", "the digest does not name this proposal")
            if operation["state"] == "approved":
                return self.report(run_id)
            if operation["state"] == "proposed" and time.time() >= operation["expires"]:
                self.store.transition(run_id, "proposed", "expired")
                raise Refused("approval_expired", "the proposal expired; verify again")
            self.store.transition(run_id, "proposed", "approved", unexpired=True, decided_by=operator[:64])
        return self.report(run_id)

    def reject(self, run_id: str, operator: str) -> dict[str, Any]:
        with self._lock(run_id):
            state = self._operation(run_id)["state"]
            self.store.transition(run_id, state, "rejected", decided_by=operator[:64])
        return self.report(run_id)

    # -- execution ---------------------------------------------------------

    def _invalidate(self, run_id: str, state: str, code: str, message: str) -> NoReturn:
        self.store.transition(run_id, state, "expired" if code == "approval_expired" else "invalidated")
        raise Refused(code, message)

    async def execute(self, run_id: str) -> dict[str, Any]:
        try:
            with self._lock(run_id):
                await self._execute(run_id)
        except Timeout as exc:
            raise Refused("run_busy", "another process holds this run") from exc
        return self.report(run_id)

    async def _execute(self, run_id: str) -> None:
        operation = self._operation(run_id)
        state, body = operation["state"], operation["body"]
        if state == "claimed":
            raise Refused("claim_unresolved", "an earlier execution stopped; use reconcile")
        if state != "approved":
            raise Refused("not_approved", f"the operation is {state}")
        if canonical_digest(body) != operation["digest"] or body["run_id"] != run_id:
            self._invalidate(run_id, state, "intent_altered", "stored intent does not match its digest")
        if time.time() >= body["expires_at"]:
            self._invalidate(run_id, state, "approval_expired", "the approval expired")
        try:
            target = load(self.store.run(run_id)["profile_path"])
        except ConfigError as exc:
            self._invalidate(run_id, state, "target_changed", exc.message)
        if (
            target.sha256 != body["contract_sha256"]
            or target.profile.target.id != body["target_id"]
            or target.profile.target.environment != body["environment"]
        ):
            self._invalidate(run_id, state, "target_changed", "profile or contract changed since approval")
        plan = Plan.model_validate(body["plan"])
        adapter = self.adapters[plan.operation]
        try:
            adapter.check(target, plan, self.environ)
        except PreconditionFailed as exc:  # other refusals (configuration) leave the approval intact
            self._invalidate(run_id, state, exc.code, exc.message)
        # Claim exactly once, before the side effect. From here a crash means "unconfirmed".
        self.store.transition(run_id, "approved", "claimed", unexpired=True)
        try:
            receipt: dict[str, Any] = dict(adapter.execute(target, plan, self.environ))
            final = "succeeded"
        except Refused as exc:
            receipt, final = {"refused": exc.code}, "not_executed"
        except Exception as exc:
            receipt = {"error": type(exc).__name__, "observed": adapter.observe(target, plan, self.environ)}
            final = "unconfirmed"
        self.store.transition(run_id, "claimed", final, receipt={**receipt, "at": now()})
        if final != "not_executed":
            await self._verify_recovery(run_id, target)

    def reconcile(self, run_id: str) -> dict[str, Any]:
        """Close a claim left by a dead process. Observes only; never dispatches again."""
        try:
            with self._lock(run_id):
                operation = self._operation(run_id)
                if operation["state"] != "claimed":
                    raise Refused("nothing_to_reconcile", f"the operation is {operation['state']}")
                plan = Plan.model_validate(operation["body"]["plan"])
                try:
                    target = load(self.store.run(run_id)["profile_path"])
                    observed = self.adapters[plan.operation].observe(target, plan, self.environ)
                except EngineError:
                    observed = "unreadable"
                self.store.transition(
                    run_id, "claimed", "unconfirmed", receipt={"observed": observed, "at": now()}
                )
        except Timeout as exc:
            raise Refused("run_busy", "an execution is still running") from exc
        return self.report(run_id)

    async def reverify(self, run_id: str) -> dict[str, Any]:
        """Verification only. Appends an attempt and never repeats the operation."""
        try:
            with self._lock(run_id):
                operation = self._operation(run_id)
                if operation["state"] not in ("succeeded", "unconfirmed"):
                    raise Refused("nothing_to_verify", f"the operation is {operation['state']}")
                target = load(self.store.run(run_id)["profile_path"])
                await self._verify_recovery(run_id, target)
        except Timeout as exc:
            raise Refused("run_busy", "another process holds this run") from exc
        return self.report(run_id)

    async def _verify_recovery(self, run_id: str, target: Target) -> None:
        """Rerun the same scenario with a new correlation id. Never raises."""
        scenario_id = self.store.run(run_id)["scenario_id"]
        try:
            if target.sha256 != self._operation(run_id)["body"]["contract_sha256"]:
                raise Refused("contract_changed", "cannot verify against a different contract")
            result = await self._journey(target, scenario_id, run_id)
        except Exception as exc:
            code = exc.code if isinstance(exc, EngineError) else type(exc).__name__
            result = {"verdict": "inconclusive", "reason_code": code}
        self.store.add_verification(run_id, {"at": now(), **result})

    # -- reporting ---------------------------------------------------------

    def report(self, run_id: str) -> dict[str, Any]:
        record = self.store.run(run_id)["record"]
        document = reports.compose(
            record,
            self.store.operation(run_id),
            self.store.history(run_id),
            self.store.verifications(run_id),
            ACTION_OUTCOME,
        )
        reports.export(self.store.directory / "engine-runs" / run_id, document)
        return document

    def purge(self, older_than_days: float) -> list[str]:
        removed = self.store.purge(older_than_days)
        for run_id in removed:
            shutil.rmtree(self.store.directory / "engine-runs" / run_id, ignore_errors=True)
            (self.store.directory / f"run-{run_id}.lock").unlink(missing_ok=True)
        return removed
