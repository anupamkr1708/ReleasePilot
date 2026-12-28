"""verify -> propose -> approve -> execute -> verify recovery, over one state machine."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NoReturn

from filelock import FileLock, Timeout
from pydantic import ValidationError

from .. import outcomes
from . import report as reports
from .browser import Browser, PlaywrightBrowser
from .budget import active_command, blocking, bounded, cleanup_seconds, command, phase, timings
from .errors import ConfigError, EngineError, PreconditionFailed, Refused
from .evidence import now
from .hosted import Generation, require
from .journey import Journey
from .netpolicy import Resolver, system_resolver
from .original import assess
from .paired import preflight
from .permissions import Grant
from .remediation import Plan, RemediationAdapter, ReviewedFile, review_text
from .spec import HostedBoundary, Target, load
from .store import Store, ownership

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
        command_seconds: float = 120,
        resolver: Resolver = system_resolver,
        environ: Mapping[str, str] = os.environ,
    ) -> None:
        self.command_seconds = command_seconds
        with command(command_seconds):
            self.store = Store(state)
            self.unfinished = self.store.pending()
        self.browser = browser
        self.resolver = resolver
        self.environ = environ
        reviewed = ReviewedFile(state, self._guard)
        self.adapters: dict[str, RemediationAdapter] = {reviewed.operation: reviewed}

    def _lock(self, run_id: str) -> FileLock:
        return ownership(self.store.directory, run_id)

    # -- verify and propose ------------------------------------------------

    def _propose(
        self, target: Target, run_id: str, result: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str | None]:
        """A proposal only when exactly one declared capability covers every failure."""
        if result["verdict"] not in ("functional_regression", "failed_request"):
            return None, "verdict_not_actionable"
        failed = {a["id"] for a in result["assertions"] if a["result"] == "failed"}
        matching = [r for r in target.profile.remediations if failed <= set(r.applies_when_failed)]
        if not failed:
            return None, "no_proven_invariant"
        if len(matching) != 1:
            return None, "no_declared_capability" if not matching else "ambiguous_capability"
        declared = matching[0]
        try:
            binding = self.store.business(run_id)
            if not binding:
                return None, "binding_missing"
            grant: Grant = binding["grant"]
            grant.validate_binding(target, target.scenario(grant.scenario), self.environ)
            plan = self.adapters[declared.operation].plan(target, declared, self.environ)
            approval_id = str(uuid.uuid4())
            expires = time.time() + target.profile.policy.approval_ttl_seconds
            plan = plan.model_copy(
                update={
                    "approval_id": approval_id,
                    "expires": expires,
                    "run_id": run_id,
                    "profile_name": Path(self.store.run(run_id)["profile_path"]).name,
                    "scenario": grant.scenario,
                    "storage_id": grant.workspace,
                    "business_id": grant.operation_id,
                }
            )
            self.adapters[declared.operation].check(target, plan, self.environ)
        except Refused as exc:
            return None, exc.code
        profile = target.profile
        body = {
            "approval_id": approval_id,
            "instance": target.profile.target.instance,
            "run_id": run_id,
            "target_id": profile.target.id,
            "environment": profile.target.environment,
            "operation": plan.operation,
            "plan": plan.model_dump(),
            "policy_version": profile.policy.version,
            "contract_sha256": target.sha256,
            "expires_at": expires,
        }
        return {"body": body, "digest": canonical_digest(body)}, None

    @active_command
    async def verify(
        self,
        profile_path: Path | str,
        scenario_id: str,
        *,
        grant_id: str = "",
        generation: Generation | None = None,
    ) -> dict[str, Any]:
        self.store.require_live()
        with phase("profile"):
            path = await blocking(Path(profile_path).resolve)
            target = await blocking(load, path)
        scenario = target.scenario(scenario_id)
        if isinstance(target.profile.write_boundary, HostedBoundary):
            if type(generation) is not Generation or self.browser is not None:
                raise Refused(
                    "operator_required", "a live hosted generation and the fixed browser are required"
                )
            await blocking(generation.check, target, scenario, self.environ, self.store, grant_id)
            await blocking(preflight)
        else:
            require(generation is None, "wrong_authority")
        run_id = str(uuid.uuid4())
        record: dict[str, Any] = {
            "run_id": run_id,
            "started": now(),
            "finished": None,
            "target": {"id": target.profile.target.id, "environment": target.profile.target.environment},
            "scenario": {"id": scenario.id, "version": scenario.version},
            "contract_sha256": target.sha256,
            "verdict": "inconclusive",
            "reason_code": "interrupted",
            "assertions": [],
            "preconditions": [],
            "evidence": [],
            "timeline": [],
            "duration_s": 0,
            "writes_dispatched": None,
            "write_uncertain": True,
            "incident": None,
            "proposal_unavailable": None,
        }

        def validate(grant: Grant) -> None:
            current = load(path)
            if current.sha256 != target.sha256:
                raise Refused("contract_changed", "contract changed during preparation")
            grant.validate_binding(current, current.scenario(scenario_id), self.environ)
            if generation:
                generation.check(current, current.scenario(scenario_id), self.environ, self.store, grant_id)

        # A fresh UUID has no prior owner. Do not wait on the event loop.
        with ownership(self.store.directory, run_id, 0):
            try:
                with phase("prepare"):
                    grant = await blocking(self.store.prepare, grant_id, record, path, validate)

                def claim(baseline: dict[str, Any]) -> None:
                    self.store.dispatch(run_id, grant, baseline, validate)

                browser = self.browser
                if scenario.mutation and browser is None and generation is None:
                    browser = PlaywrightBrowser()
                journey = Journey(
                    target,
                    scenario,
                    run_id,
                    browser=browser,
                    generation=generation,
                    grant=grant,
                    claim=claim,
                    revalidate=validate,
                    resolver=self.resolver,
                    environ=self.environ,
                )
                with phase("journey"):
                    result = await journey.run()
                record.update(result, finished=now())
                with phase("original"):
                    proof = (
                        await blocking(assess, str(path), grant, record, self.environ)
                        if result["writes_dispatched"]
                        else None
                    )
                if proof and record["verdict"] == "pass" and proof["verdict"] != "pass":
                    record.update(verdict=proof["verdict"], reason_code=proof["reason_code"])
                record["initial_proof"] = proof
                record["phase_seconds"] = timings()

                def persist() -> dict[str, Any]:
                    self.store.finish(record, bool(proof and proof["committed"]))
                    operation, unavailable = self._propose(target, run_id, record)
                    self.store.propose(run_id, operation, unavailable)
                    return self._publish(run_id)

                return await blocking(persist)
            except (asyncio.CancelledError, Refused, sqlite3.Error):
                # The conditional update never settles a dispatched intent.
                try:
                    with command(cleanup_seconds(), cleanup=True):
                        await blocking(self.store.abandon_prepared, run_id)
                except (sqlite3.Error, Refused) as exc:
                    # The original exception (particularly cancellation) takes precedence.
                    # The still-prepared row remains discoverable via pending.
                    import logging

                    logging.getLogger(__name__).warning("journal cleanup pending (%s)", type(exc).__name__)
                raise

    # -- decisions ---------------------------------------------------------

    def _operation(self, run_id: str) -> dict[str, Any]:
        self.store.require_live()
        if self.store.business(run_id) is None:
            self.store.run(run_id)
            raise Refused("legacy_run", "historical runs are observation only")
        operation = self.store.operation(run_id)
        if operation is None:
            self.store.run(run_id)
            raise Refused("no_proposal", "this run has no proposed operation")
        return operation

    @bounded
    def review(self, run_id: str) -> str:
        with self._lock(run_id):
            operation = self._operation(run_id)
            _, plan = self._binding(run_id, operation)
            return review_text(self.store.directory, plan.review_sha256)

    @bounded
    def approve(self, run_id: str, digest: str, operator: str) -> dict[str, Any]:
        """The operator repeats the digest of what they reviewed."""
        with self._lock(run_id):
            operation = self._operation(run_id)
            if digest != operation["digest"]:
                raise Refused("digest_mismatch", "the digest does not name this proposal")
            if operation["state"] == "approved":
                self._validated(run_id, operation)
                return self._publish(run_id)
            if operation["state"] == "proposed" and time.time() >= operation["expires"]:
                self.store.transition(run_id, "proposed", "expired")
                raise Refused("approval_expired", "the proposal expired; verify again")
            if operation["state"] == "proposed":
                self._validated(run_id, operation)
            self.store.transition(run_id, "proposed", "approved", unexpired=True, decided_by=operator[:64])
            return self._publish(run_id)

    @bounded
    def reject(self, run_id: str, operator: str) -> dict[str, Any]:
        with self._lock(run_id):
            state = self._operation(run_id)["state"]
            self.store.transition(run_id, state, "rejected", decided_by=operator[:64])
            return self._publish(run_id)

    # -- execution ---------------------------------------------------------

    def _invalidate(self, run_id: str, state: str, code: str, message: str) -> NoReturn:
        self.store.transition(run_id, state, "expired" if code == "approval_expired" else "invalidated")
        raise Refused(code, message)

    def _binding(self, run_id: str, operation: dict[str, Any]) -> tuple[Target, Plan]:
        body = operation["body"]
        if canonical_digest(body) != operation["digest"] or body.get("run_id") != run_id:
            raise PreconditionFailed("intent_altered", "stored intent differs")
        try:
            plan = Plan.model_validate(body["plan"])
        except (ValidationError, KeyError) as exc:
            raise PreconditionFailed("binding_missing", "a new review is required") from exc
        try:
            path = Path(self.store.run(run_id)["profile_path"])
            target = load(path)
        except (OSError, ConfigError) as exc:
            raise PreconditionFailed("target_changed", "profile cannot be verified") from exc
        business = self.store.business(run_id)
        info = target.profile.target
        if not business or (
            plan.run_id != run_id
            or plan.approval_id != operation["approval_id"]
            or plan.approval_id != body.get("approval_id")
            or plan.expires != operation["expires"]
            or plan.expires != body.get("expires_at")
            or plan.operation != body.get("operation")
            or plan.operation not in self.adapters
            or target.sha256 != body.get("contract_sha256")
            or target.sha256 != plan.contract
            or plan.profile_name != path.name
            or info.instance != body.get("instance")
            or info.id != body.get("target_id")
            or info.environment != body.get("environment")
            or "remediation_write" not in info.allowed_effects
            or target.profile.policy.version != body.get("policy_version")
        ):
            raise PreconditionFailed("target_changed", "repair binding differs")
        grant: Grant = business["grant"]
        if (
            grant.operation_id != plan.business_id
            or grant.workspace != plan.storage_id
            or grant.scenario != plan.scenario
        ):
            raise PreconditionFailed("target_changed", "original storage binding differs")
        try:
            grant.validate_binding(target, target.scenario(grant.scenario), self.environ)
        except Refused as exc:
            if exc.code == "workspace_not_configured":
                raise
            raise PreconditionFailed(exc.code, "managed instance differs") from exc
        return target, plan

    def _guard(self, plan: Plan) -> None:
        self.store.require_live()
        op = self._operation(plan.run_id)
        if op["state"] != "claimed" or self._binding(plan.run_id, op)[1] != plan:
            raise PreconditionFailed("intent_altered", "claim changed before dispatch")

    def _validated(self, run_id: str, operation: dict[str, Any]) -> tuple[Target, Plan]:
        try:
            target, plan = self._binding(run_id, operation)
            if time.time() >= plan.expires:
                raise PreconditionFailed("approval_expired", "the approval expired")
            self.adapters[plan.operation].check(target, plan, self.environ)
            return target, plan
        except PreconditionFailed as exc:
            self._invalidate(run_id, operation["state"], exc.code, exc.message)

    @active_command
    async def execute(self, run_id: str) -> dict[str, Any]:
        return await blocking(self._owned_execute, run_id)

    def _owned_execute(self, run_id: str) -> dict[str, Any]:
        self.store.require_live()
        try:
            with self._lock(run_id):
                self._execute(run_id)
                return self._publish(run_id)
        except Timeout as exc:
            raise Refused("run_busy", "another process holds this run") from exc

    def _execute(self, run_id: str) -> None:
        operation = self._operation(run_id)
        state = operation["state"]
        if state == "claimed":
            raise Refused("claim_unresolved", "an earlier execution stopped; use reconcile")
        if state != "approved":
            raise Refused("not_approved", f"the operation is {state}")
        target, plan = self._validated(run_id, operation)
        adapter = self.adapters[plan.operation]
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
        with command(cleanup_seconds(), cleanup=True):
            self.store.transition(run_id, "claimed", final, receipt={**receipt, "at": now()})
        if final != "not_executed":
            self._verify_recovery(run_id)

    @bounded
    def reconcile(self, run_id: str) -> dict[str, Any]:
        """Close a claim left by a dead process. Observes only; never dispatches again."""
        self.store.require_live()
        try:
            with self._lock(run_id):
                operation = self._operation(run_id)
                if operation["state"] != "claimed":
                    raise Refused("nothing_to_reconcile", f"the operation is {operation['state']}")
                try:
                    target, plan = self._binding(run_id, operation)
                    observed = self.adapters[plan.operation].observe(target, plan, self.environ)
                except (EngineError, OSError):
                    observed = "unreadable"
                self.store.transition(
                    run_id, "claimed", "unconfirmed", receipt={"observed": observed, "at": now()}
                )
                return self._publish(run_id)
        except Timeout as exc:
            raise Refused("run_busy", "an execution is still running") from exc

    @active_command
    async def reverify(self, run_id: str) -> dict[str, Any]:
        return await blocking(self._owned_reverify, run_id)

    def _owned_reverify(self, run_id: str) -> dict[str, Any]:
        self.store.require_live()
        try:
            with self._lock(run_id):
                operation = self._operation(run_id)
                if operation["state"] not in ("succeeded", "unconfirmed"):
                    raise Refused("nothing_to_verify", f"the operation is {operation['state']}")
                self._verify_recovery(run_id)
                return self._publish(run_id)
        except Timeout as exc:
            raise Refused("run_busy", "another process holds this run") from exc

    @bounded
    def reconcile_business(self, run_id: str) -> dict[str, Any]:
        """Read only. A lost process releases the same lock that protects active dispatch."""
        self.store.require_live()
        try:
            with self._lock(run_id):
                self._verify_recovery(run_id)
                return self._publish(run_id)
        except Timeout as exc:
            raise Refused("run_busy", "an owner is still active") from exc

    def _verify_recovery(self, run_id: str) -> None:
        self.store.require_live()
        business = self.store.business(run_id)
        if not business:
            raise Refused("legacy_run", "there is no immutable business identity")
        row = self.store.run(run_id)
        grant = business["grant"]
        if business["state"] in {"prepared", "confirmed_not_executed"}:
            result = {
                "at": now(),
                "operation_id": grant.operation_id,
                "correlation_id": grant.key,
                "committed": False,
                "verdict": "inconclusive",
                "reason_code": "never_dispatched",
                "writes_dispatched": 0,
            }
        else:
            result = assess(row["profile_path"], grant, row["record"], self.environ)
        self.store.observe(run_id, business["state"], result)

    # -- reporting ---------------------------------------------------------

    @bounded
    def report(self, run_id: str) -> dict[str, Any]:
        try:
            with self._lock(run_id):
                return self._publish(run_id)
        except Timeout as exc:
            raise Refused("run_busy", "run already owned") from exc

    def _publish(self, run_id: str) -> dict[str, Any]:
        """Caller owns the run from before snapshot acquisition through publication."""
        document = reports.from_snapshot(self.store.snapshot(run_id), ACTION_OUTCOME)
        reports.export(self.store.directory / "engine-runs" / run_id, document)
        return document

    @bounded
    def purge(self, older_than_days: float) -> list[str]:
        return self.store.purge(older_than_days)
