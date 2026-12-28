"""One scenario execution: observe, act once per step, collect evidence, assert.

The runner follows the contract literally. It never picks a similar control, never
repeats a side-effecting click, and after a doubtful click it goes straight to
read-only evidence collection.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx

from . import evidence as sources
from . import incidents, paired
from .assertions import AssertionResult, Evidence, evaluate, present, same, value_at, verdict
from .browser import Browser, Request, Session
from .budget import blocking, phase, remaining
from .errors import EngineError, PolicyError
from .hosted import Generation, require
from .netpolicy import Pinned, Resolver, origin_of, pin, system_resolver
from .original import verify_link
from .permissions import Grant, arguments, digest
from .snapshot import Node, Page
from .spec import (
    Assertion,
    HostedBoundary,
    Locator,
    RestSource,
    Scenario,
    Step,
    Target,
    UiField,
    require_boundary,
)


class Stop(Exception):
    """A journey that cannot continue safely."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code, self.detail = code, detail


@dataclass
class Trace:
    started: float = field(default_factory=time.monotonic)
    events: list[dict[str, Any]] = field(default_factory=list)

    def add(self, event: str, **data: Any) -> None:
        self.events.append(
            {"t": round(time.monotonic() - self.started, 3), "at": sources.now(), "event": event, **data}
        )


def workspace_of(target: Target, environ: Mapping[str, str]) -> Path | None:
    name = target.profile.workspace_env
    value = environ.get(name, "") if name else ""
    if not value:
        return None
    path = Path(value)
    return path.resolve() if path.is_absolute() and path.is_dir() else None


def _compile(locator: Locator) -> re.Pattern[str]:
    assert locator.template is not None
    kinds = {f.name: f.type for f in locator.fields}
    parts = re.split(r"\{([^{}]*)\}", locator.template)
    pattern = ""
    for index, part in enumerate(parts):
        if index % 2 == 0:
            pattern += re.escape(part)
        else:
            body = r"-?\d{1,15}" if kinds[part] == "integer" else r"[A-Za-z0-9_-]{1,128}"
            pattern += f"(?P<{part}>{body})"
    return re.compile(pattern)


def matches(page: Page, locator: Locator) -> list[Node]:
    same_role = [n for n in page.nodes if n.role == locator.role]
    if locator.name is not None:
        return [n for n in same_role if n.name == locator.name]
    pattern = _compile(locator)
    return [n for n in same_role if n.name is not None and pattern.fullmatch(n.name)]


def read_field(page: Page, spec: UiField) -> tuple[bool, Any]:
    """(resolved, value). Anything other than exactly one well-typed node is unresolved."""
    found = matches(page, spec.locator)
    if len(found) != 1:
        return False, None
    node = found[0]
    if spec.locator.template is not None:
        match = _compile(spec.locator).fullmatch(node.name or "")
        assert match is not None
        return True, {
            f.name: int(match[f.name]) if f.type == "integer" else match[f.name] for f in spec.locator.fields
        }
    if node.value is None:
        return False, None
    if spec.type == "integer":
        if not re.fullmatch(r"-?\d{1,15}", node.value):
            return False, None
        return True, int(node.value)
    return True, node.value[:500]


class Journey:
    def __init__(
        self,
        target: Target,
        scenario: Scenario,
        run_id: str,
        *,
        browser: Browser | None,
        generation: Generation | None = None,
        grant: Grant,
        claim: Callable[[dict[str, Any]], None],
        revalidate: Callable[[Grant], None],
        resolver: Resolver = system_resolver,
        environ: Mapping[str, str] = os.environ,
    ) -> None:
        self.target, self.scenario, self.run_id = target, scenario, run_id
        self.generation = generation
        self.exchange_digest: str | None = None
        self.browser, self.resolver, self.environ = browser, resolver, environ
        self.budgets = target.profile.budgets
        self.grant, self.claim, self.revalidate = grant, claim, revalidate
        self.correlation_id = grant.key
        self.values = {"correlation_id": self.correlation_id} | {
            f"input.{k}": v for k, v in scenario.inputs.items()
        }
        self.trace = Trace()
        self.calls = 0
        self.cursor: list[Request] = []
        self.writes_dispatched = 0
        self.write_uncertain = False
        self.dispatch_started: float | None = None
        self.dispatch_lower_bound: float | None = None
        self.pins: list[Pinned] = []
        self.evidence: dict[str, Evidence] = {}

    # -- evidence ----------------------------------------------------------

    def context(self, correlation: str | None) -> sources.Context:
        return sources.Context(
            run_id=self.run_id,
            target_id=self.target.profile.target.id,
            scenario_id=self.scenario.id,
            correlation_id=correlation,
            values=self.values,
            pin=self.pins[0] if self.pins else None,
            workspace=workspace_of(self.target, self.environ),
            max_bytes=self.budgets.evidence_bytes,
            timeout=min(self.budgets.tool_seconds, 5),
            environ=self.environ,
            instance=None if self.generation else self.grant.instance,
            dispatch_lower_bound=self.dispatch_lower_bound,
            payload=arguments(self.scenario, self.grant.key, self.scenario.mutation.payload)
            if self.scenario.mutation
            else {},
        )

    async def collect(self, ref: str, source_id: str, correlation: str | None) -> None:
        source = next(s for s in self.target.profile.evidence_sources if s.id == source_id)
        context = self.context(correlation)
        try:
            await blocking(self.revalidate, self.grant)
            with phase("evidence"):
                item = await sources.ADAPTERS[source.adapter].collect(ref, source, context)
            await blocking(self.revalidate, self.grant)
            if isinstance(source, RestSource) and source.linked_id and item.status == "observed":
                await blocking(
                    verify_link,
                    self.target,
                    self.scenario,
                    self.environ,
                    self.grant,
                    value_at(item.payload, source.linked_id),
                )
        except EngineError as exc:
            item = context.record(
                ref,
                source.adapter,
                "http" if source.adapter == "rest" else "application_state",
                "unavailable",
                detail=exc.code,
            )
        self.evidence[ref] = item
        self.trace.add("evidence", ref=ref, status=item.status, detail=item.detail)

    def refs(self, assertions: list[Assertion]) -> list[str]:
        out: list[str] = []
        for a in assertions:
            for ref in (a.evidence, a.expected_from.evidence if a.expected_from else None):
                if ref and ref not in out:
                    out.append(ref)
        return out

    async def healthy(self) -> str | None:
        if getattr(self, "generation", None):
            await blocking(self.revalidate, self.grant)
        elif self.scenario.mutation:
            try:
                status, body = await sources.fetch(self.pins[0], "/.well-known/rp-instance", {}, 4096, 3)
                if status != 200 or sources.decode(body) != {"instance": self.grant.instance[1:]}:
                    return "health_check_failed"
            except (ValueError, EngineError, httpx.HTTPError) as exc:
                self.trace.add("instance_unavailable", error=type(exc).__name__)
                return "target_unreachable"
        health = self.target.profile.health
        if health is None:
            return None
        try:
            if health.seconds is None:
                status, body = await sources.fetch(self.pins[0], health.path, {}, 4096, 3)
                document = sources.decode(body)
            else:
                cap = remaining(health.seconds)
                end = time.monotonic() + cap
                async with asyncio.timeout(cap):
                    status, body = await sources.fetch(self.pins[0], health.path, {}, 4096, cap)
                    document = sources.decode(body)
                if time.monotonic() >= end:
                    return "health_check_failed"
        except (ValueError, RecursionError):
            return "health_check_failed"
        except Exception as exc:  # transport and budget errors: the target did not answer
            self.trace.add("health_error", error=type(exc).__name__)
            return "target_unreachable"
        ok = status == 200 and present(document, health.pointer)
        ok = ok and same(value_at(document, health.pointer), health.equals)
        return None if ok else "health_check_failed"

    # -- browser -----------------------------------------------------------

    def spend(self) -> None:
        self.calls += 1
        if self.calls > self.budgets.browser_calls:
            raise Stop("browser_failure", "browser_call_budget")

    async def observe(self, session: Session) -> Page:
        self.spend()
        page = await session.observe()
        try:
            here = origin_of(page.url)
        except PolicyError:
            raise Stop("origin_violation", "non_http_page") from None
        if here not in [p.origin for p in self.pins]:
            raise Stop("origin_violation", "page_left_allowed_origins")
        return page

    async def locate(self, session: Session, step: Step) -> tuple[Page, Node]:
        """Exactly one enabled match, waiting a bounded number of polls for none to appear."""
        for poll in range(self.budgets.wait_polls):
            page = await self.observe(session)
            found = matches(page, step.target)
            if len(found) > 1:
                raise Stop("control_unresolved", "ambiguous_control")
            ready = found and not found[0].disabled
            if ready and (step.action == "wait_for" or found[0].ref):
                return page, found[0]
            if poll + 1 < self.budgets.wait_polls:
                await asyncio.sleep(remaining(self.budgets.poll_seconds))
        raise Stop("control_unresolved", "control_not_found")

    async def run_steps(self, session: Session) -> None:
        for index, step in enumerate(self.scenario.steps):
            began = time.monotonic()
            _, node = await self.locate(session, step)
            if step.action != "wait_for":
                ref = node.ref
                assert ref is not None
                self.spend()
                value = sources.render(step.value, self.values) if step.value is not None else ""
                if step.side_effect:
                    if self.writes_dispatched or index != self.grant.step:
                        raise Stop("invalid_dispatch")
                    self.spend()
                    self.cursor = list(await session.requests())
                    # The one-shot boundary cannot accept this grant until the durable claim.
                    self.dispatch_started = time.monotonic()
                    await blocking(self.claim, self.baseline)
                    await blocking(self.revalidate, self.grant)
                    remaining(1)
                    self.grant.check_time()
                    self.writes_dispatched += 1
                    self.trace.add("write_dispatch", step=index)
                try:
                    if step.action == "click":
                        await session.click(ref)
                    elif step.action == "select":
                        await session.select(ref, value)
                    else:
                        await session.fill(ref, value)
                except Exception as exc:
                    if not step.side_effect:
                        raise
                    # The click may have reached the application. Never repeat it.
                    self.write_uncertain = True
                    self.trace.add("write_uncertain", step=index, error=type(exc).__name__)
                    # Read-only waits may still run. Any later interaction depends on an
                    # unknown state, so the journey is unfinished and cannot pass.
                    if any(s.action != "wait_for" for s in self.scenario.steps[index + 1 :]):
                        raise Stop("write_uncertain") from None
                    continue
            self.trace.add(
                "step",
                index=index,
                action=step.action,
                role=step.target.role,
                duration_s=round(time.monotonic() - began, 3),
            )

    async def settle(self, session: Session) -> None:
        """Collect response statuses and UI fields, polling until both are present."""
        wanted = self.scenario.responses
        observed: dict[str, list[int | None]] = {}
        ui: dict[str, Any] = {}
        unresolved: list[str] = list(self.scenario.ui_fields)
        for poll in range(self.budgets.wait_polls):
            page = await self.observe(session)
            ui, unresolved = {}, []
            for name, spec in self.scenario.ui_fields.items():
                ok, value = read_field(page, spec)
                if ok:
                    ui[name] = value
                else:
                    unresolved.append(name)
            self.spend()
            log = await session.requests()
            stable = log[: len(self.cursor)] == self.cursor
            window = log[len(self.cursor) :] if stable else []
            observed = {
                r.id: [
                    entry.status
                    for entry in window
                    if entry.method == r.method and entry.url == str(self.pins[0].origin) + r.path
                ]
                for r in wanted
            }
            if not unresolved and all(v and None not in v for v in observed.values()):
                break
            if poll + 1 < self.budgets.wait_polls:
                await asyncio.sleep(remaining(self.budgets.poll_seconds))
        if not stable:
            self.trace.add("network_cursor_changed")
        context = self.context(self.correlation_id)
        if self.scenario.ui_fields:
            self.evidence["ui"] = context.record(
                "ui", "playwright", "browser_ui", "observed", payload=ui, unresolved=unresolved
            )
        for expectation in wanted:
            seen = observed[expectation.id]
            status = seen[0] if len(seen) == 1 and stable else None
            proven = (
                type(status) is int
                and 100 <= status <= 599
                and await self.receipt(expectation.method, expectation.path, status)
            )
            ref = f"response:{expectation.id}"
            if (
                proven
                and status is not None
                and 200 <= status < 300
                and any(
                    rule.evidence == ref
                    and rule.pointer == "/status"
                    and rule.op == "equals"
                    and rule.expected == status
                    for rule in self.scenario.assertions
                )
            ):
                # Response arrival is NOT acceptance time. Use the earlier local sample
                # only after a unique successful exchange and matching boundary receipt.
                self.dispatch_lower_bound = self.dispatch_started
            self.evidence[ref] = context.record(
                ref,
                "playwright",
                "browser_network",
                "observed" if proven else "unavailable",
                detail=None
                if proven
                else ("response_ambiguous" if not stable or len(seen) > 1 else "response_unproven"),
                payload={"status": status, "count": 1} if proven else None,
                provenance={"method": expectation.method, "matches": len(seen)},
            )

    async def receipt(self, method: str, path: str, status: int) -> bool:
        """MCP has no request id. Require corroboration from the one-shot fixture boundary."""
        grant = self.grant
        try:
            code, body = await sources.fetch(
                self.pins[0],
                "/.well-known/rp-receipt",
                {"X-RP-Operation": grant.operation_id},
                4096,
                min(3, self.budgets.tool_seconds),
            )
            expected = {
                "operation": grant.operation_id,
                "scope": grant.scope,
                "instance": grant.instance,
                "payload": grant.payload_digest,
                "method": method,
                "path": path,
                "status": status,
            }
            return code == 200 and digest(sources.decode(body)) == digest(expected)
        except (EngineError, httpx.HTTPError, ValueError, RecursionError):
            return False

    async def drive(self) -> str | None:
        """Run the browser part. Returns a stop code, or None if every step completed."""
        policy = self.target.profile.write_boundary
        if isinstance(policy, HostedBoundary):
            assert self.generation
            return await paired.drive(self, self.generation, policy)
        url = str(self.pins[0].origin) + self.scenario.entry
        if self.scenario.correlation.query_param:
            joiner = "&" if "?" in url else "?"
            url += joiner + urlencode({self.scenario.correlation.query_param: self.correlation_id})
        stop: str | None = None
        deadline = asyncio.timeout(remaining(self.budgets.journey_seconds))
        try:
            if self.browser is None:
                raise Stop("interactive_read_refused")
            async with deadline, self.browser.open(self.pins, self.budgets.tool_seconds) as session:
                try:
                    self.spend()
                    await session.navigate(url)
                    await self.run_steps(session)
                except Stop as exc:
                    stop = exc.code
                    self.trace.add("stopped", code=exc.code, detail=exc.detail)
                # After any dispatched write, what the browser saw is still evidence.
                if stop is None or (self.writes_dispatched and stop != "origin_violation"):
                    try:
                        await self.settle(session)
                    except Stop as exc:
                        stop = stop or exc.code
                        self.trace.add("stopped", code=exc.code, detail=exc.detail)
        except TimeoutError:
            stop = "browser_timeout"
            self.trace.add("stopped", code=stop)
        except Exception as exc:
            inner: BaseException = exc
            while isinstance(inner, BaseExceptionGroup) and inner.exceptions:
                inner = inner.exceptions[0]
            stop = "browser_failure"
            detail = inner.code if isinstance(inner, EngineError) else type(inner).__name__
            if deadline.expired():  # teardown under cancellation can surface as other errors
                stop = "browser_timeout"
            self.trace.add("stopped", code=stop, detail=detail)
        return stop

    # -- whole run ---------------------------------------------------------

    @staticmethod
    def _result(item: AssertionResult) -> dict[str, Any]:
        return dict(
            item.model_dump(), expected=sources.minimal(item.expected), actual=sources.minimal(item.actual)
        )

    async def run(self) -> dict[str, Any]:
        profile, scenario = self.target.profile, self.scenario
        require_boundary(profile)
        require(
            isinstance(profile.write_boundary, HostedBoundary) == (self.generation is not None),
            "operator_required",
        )
        await blocking(self.revalidate, self.grant)
        self.grant.check_time()
        if scenario.mutation:
            # Only an operator-controlled disposable loopback transport is supported.
            with phase("resolve"):
                self.pins = await blocking(pin, profile.connection, "local", self.resolver)
            if len(self.pins) != 1 or self.pins[0].address != "127.0.0.1":
                raise PolicyError("unsupported_session", "an isolated loopback instance is required")
            if self.generation:
                require(str(self.pins[0].origin) == self.generation.origin)
        else:
            # An observation has no network capability. Only SQLite sources can compile here.
            self.pins = []
        self.trace.add("destinations_pinned", count=len(self.pins))
        results: list[AssertionResult] = []
        with phase("health"):
            stop = await self.healthy()
        if stop is None and scenario.preconditions:
            for ref in self.refs(scenario.preconditions):
                await self.collect(ref, ref.removeprefix("before:"), None)
            checks = [evaluate(a, self.evidence, self.correlation_id) for a in scenario.preconditions]
            results_before = [self._result(c) for c in checks]
            if any(c.result != "passed" for c in checks):
                stop, results = "precondition_unmet", checks
        else:
            results_before = []
        if stop is None:
            for ref in self.refs(scenario.assertions):
                if ref.startswith("before:") and ref not in self.evidence:
                    await self.collect(ref, ref[7:], None)
            self.baseline = {
                "preconditions": results_before,
                "inputs_sha256": digest(scenario.inputs),
                "before": {
                    ref: {
                        a.pointer: sources.minimal(value_at(item.payload, a.pointer))
                        for a in scenario.preconditions
                        if a.evidence == ref
                    }
                    for ref, item in self.evidence.items()
                    if ref.startswith("before:")
                },
            }
            if scenario.mutation:
                with phase("browser"):
                    stop = await self.drive()
            # A journey that stopped before writing has nothing to assert against.
            if stop is None or self.writes_dispatched:
                for ref in self.refs(scenario.assertions):
                    if ref in {s.id for s in profile.evidence_sources}:
                        await self.collect(ref, ref, self.correlation_id)
                results = [evaluate(a, self.evidence, self.correlation_id) for a in scenario.assertions]
        outcome, reason = verdict(results) if results else ("inconclusive", stop or "nothing_asserted")
        if self.generation and self.writes_dispatched:
            policy = profile.write_boundary
            assert isinstance(policy, HostedBoundary)
            item = self.evidence.get(policy.storage_source)
            if self.exchange_digest is None or not item or item.status != "observed":
                outcome, reason = "inconclusive", "exchange_or_storage_unavailable"
            elif digest(item.payload) != self.exchange_digest:
                outcome, reason = "inconclusive", "exchange_storage_conflict"
        if stop == "precondition_unmet" or stop == "origin_violation":
            outcome, reason = "inconclusive", stop
        elif stop in ("health_check_failed", "target_unreachable"):
            outcome, reason = "service_unavailable", stop
        elif stop and outcome == "inconclusive":
            reason = stop
        elif stop and outcome == "pass":
            # An unfinished journey cannot pass, whatever the stored state says.
            outcome, reason = "inconclusive", stop
        items = list(self.evidence.values())
        incident = incidents.build(
            run_id=self.run_id,
            target_id=profile.target.id,
            scenario_id=scenario.id,
            severity=scenario.severity,
            verdict=outcome,
            reason_code=reason,
            results=results,
            evidence=items,
        )
        pointers: dict[str, set[str]] = {}
        for a in scenario.preconditions + scenario.assertions:
            pointers.setdefault(a.evidence, set()).add(a.pointer)
            if a.expected_from and a.expected_from.evidence:
                pointers.setdefault(a.expected_from.evidence, set()).add(a.expected_from.pointer or "")
        return {
            "verdict": outcome,
            **({"exchange_digest": self.exchange_digest} if self.generation else {}),
            "reason_code": reason,
            "correlation_id": self.correlation_id,
            "writes_dispatched": self.writes_dispatched,
            "write_uncertain": self.write_uncertain,
            "preconditions": results_before,
            "assertions": [self._result(r) for r in results],
            "evidence": [sources.project(e, pointers.get(e.ref, set())).model_dump() for e in items],
            "incident": incident.model_dump() if incident else None,
            "timeline": self.trace.events,
            "duration_s": round(time.monotonic() - self.trace.started, 3),
        }
