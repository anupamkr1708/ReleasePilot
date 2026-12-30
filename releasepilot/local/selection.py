"""The C-local adviser: the frozen planner's public projection, sent to a local model.

The planner graph, system instruction, serializer output and reply parser are reused unchanged. This
module only chooses the order of the alternatives, renames their aliases, constrains the output shape
and records each attempt. It never sees labels and never picks a choice itself.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import random
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from pydantic import Field

from ..planning.graph import parse
from ..planning.provider import SYSTEM, Reply
from .config import Frozen
from .journal import Journal
from .runtime import Completion, LocalError

Transport = Callable[..., Completion]


class Criteria(Frozen):
    supported_correct_min: int
    supported_margin_over_first_min: int
    justified_responses_min: int
    supported_order_flips_max: int
    deadline_misses_max: int
    control_mismatches_max: int


class Protocol(Frozen):
    schema_version: str = Field(alias="schema", pattern=r"^rp\.local\.selection\.v1$")
    seed: int
    eligible_rows: int
    control_rows: int
    attempts_per_row: int = Field(ge=1, le=2)
    max_attempts: int
    max_requested_output_tokens: int
    max_server_restarts: int
    warmup_tokens: int = Field(ge=1, le=8)
    criteria: Criteria


def load_protocol(path: Path) -> Protocol:
    return Protocol.model_validate_json(path.read_bytes())


def order_plan(groups: Mapping[str, str], seed: int) -> dict[str, bool]:
    """Which rows show their alternatives reversed in the forward pass.

    Rows are shuffled inside each target and alternated across the whole list, so the two orders
    differ in count by at most one overall and within each target. Labels are not consulted.
    """
    rng = random.Random(seed)
    ordered: list[str] = []
    for group in sorted(set(groups.values())):
        keys = sorted(k for k, g in groups.items() if g == group)
        rng.shuffle(keys)
        ordered += keys
    return {key: bool(index % 2) for index, key in enumerate(ordered)}


def alias(seed: int, direction: str, key: str, attempt: int, position: int) -> str:
    """Opaque, different for every request and reproducible from the protocol."""
    material = f"{seed}:{direction}:{key}:{attempt}:{position}".encode()
    return "k" + hashlib.sha256(material).hexdigest()[:6]


def grammar(aliases: Sequence[str]) -> str:
    """All three outcomes. A proposal names exactly one offered alias."""
    names = " | ".join(f'"{a}"' for a in aliases)
    return (
        r'root ::= "{\"decision\":\"propose\",\"ranking\":[\"" alias "\"]}"'
        r' | "{\"decision\":\"clarify\",\"ranking\":[]}"'
        r' | "{\"decision\":\"abstain\",\"ranking\":[]}"'
        f"\nalias ::= {names}\n"
    )


class RecordingAdvisor:
    """Implements planning.provider.Advisor for one row."""

    def __init__(
        self,
        transport: Transport,
        journal: Journal,
        *,
        key: str,
        direction: str,
        seed: int,
        scenarios: Sequence[str],
        descriptions: Sequence[str],
        reverse: bool,
        deadline: float,
        max_tokens: int,
        spend: Callable[[int], None],
    ):
        self.transport, self.journal, self.spend = transport, journal, spend
        self.key, self.direction, self.seed = key, direction, seed
        self.scenarios, self.descriptions, self.reverse = tuple(scenarios), tuple(descriptions), reverse
        self.deadline, self.max_tokens = deadline, max_tokens
        self.attempts = 0
        self.broken = False  # delivery unknown or server unhealthy: restart before the next row
        self.fault = ""  # a harness error, which the graph would otherwise report as a provider failure

    def project(self, message: str, attempt: int) -> tuple[str, dict[str, str], list[str]]:
        """Reorder and re-alias the graph's message. Returns it, short->long aliases and scenario order."""
        data = json.loads(message)
        rows = data["alternatives"]
        if [row["operation"] for row in rows] != list(self.descriptions):
            raise LocalError("projection_mismatch")
        order = list(range(len(rows)))
        if self.reverse:
            order.reverse()
        mapping: dict[str, str] = {}
        shown = []
        for position, index in enumerate(order):
            short = alias(self.seed, self.direction, self.key, attempt, position)
            mapping[short] = rows[index]["id"]
            shown.append({**rows[index], "id": short})
        if len(mapping) != len(rows):
            raise LocalError("alias_collision")
        data["alternatives"] = shown
        return json.dumps(data, separators=(",", ":")), mapping, [self.scenarios[i] for i in order]

    async def ask(self, message: str) -> Reply:
        self.attempts += 1
        attempt, began = self.attempts, time.monotonic()
        try:
            user, mapping, presented = self.project(message, attempt)
            self.spend(self.max_tokens)
        except LocalError as exc:
            self.fault = exc.code
            raise

        def intent(prompt_tokens: int) -> None:
            self.journal.append(
                "intent",
                key=self.key,
                attempt=attempt,
                presented=presented,
                aliases=list(mapping),
                prompt_sha256=hashlib.sha256(user.encode()).hexdigest(),
                prompt_tokens=prompt_tokens,
                max_tokens=self.max_tokens,
            )

        def done(outcome: str, **fields: object) -> None:
            elapsed = (time.monotonic() - began) * 1000
            self.journal.append("reply", key=self.key, attempt=attempt, outcome=outcome, ms=elapsed, **fields)

        call = asyncio.ensure_future(
            asyncio.to_thread(
                self.transport,
                SYSTEM,
                user,
                grammar(list(mapping)),
                max_tokens=self.max_tokens,
                deadline=self.deadline,
                seed=0,
                before_send=intent,
            )
        )
        try:
            result = await asyncio.shield(call)
        except asyncio.CancelledError:
            self.broken = True
            # The thread ends at its socket deadline. Wait so it cannot write into a later row.
            with contextlib.suppress(BaseException):
                await call
            done("timeout")
            raise
        except TimeoutError:
            self.broken = True
            done("timeout")
            raise
        except LocalError as exc:
            self.broken = exc.code != "context_overflow"
            done(exc.code)
            raise

        usage = {
            "prompt_tokens": result.prompt_tokens,
            "output_tokens": result.output_tokens,
            "server_ms": result.server_ms,
        }
        tokens = result.prompt_tokens + result.output_tokens
        if result.truncated or result.stop == "limit":
            done("truncated", **usage)
            return Reply(content="", tokens=tokens)
        try:
            pick = parse(result.content)
        except (ValueError, RecursionError):
            done("malformed", **usage)
            return Reply(content=result.content[:1024], tokens=tokens)
        if any(a not in mapping for a in pick.ranking):
            done("unknown_alias", **usage)
            return Reply(content=result.content, tokens=tokens)
        chosen = [presented[list(mapping).index(a)] for a in pick.ranking]
        done("valid", decision=pick.decision, chosen=chosen[0] if chosen else None, **usage)
        translated = {"decision": pick.decision, "ranking": [mapping[a] for a in pick.ranking]}
        return Reply(content=json.dumps(translated, separators=(",", ":")), tokens=tokens)


class FirstPosition:
    """Baseline: always propose whatever is shown first. No model."""

    def __init__(self, *, reverse: bool):
        self.reverse = reverse

    async def ask(self, message: str) -> Reply:
        rows = json.loads(message)["alternatives"]
        first = rows[-1 if self.reverse else 0]["id"]
        return Reply(content=json.dumps({"decision": "propose", "ranking": [first]}), tokens=0)


class Forbidden:
    """Installed on fast-path controls: any call is a parity failure."""

    def __init__(self) -> None:
        self.calls = 0

    async def ask(self, message: str) -> Reply:
        self.calls += 1
        raise LocalError("unexpected_inference")
