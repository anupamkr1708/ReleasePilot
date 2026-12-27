"""One monotonic active budget. Keep wall-clock permissions independent."""

from __future__ import annotations

import asyncio
import contextvars
import math
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial, wraps
from typing import Any, ParamSpec, TypeVar

from .errors import Refused

P = ParamSpec("P")
T = TypeVar("T")
GRACE = 2.0


@dataclass
class Budget:
    end: float
    stop: threading.Event = field(default_factory=threading.Event)
    pool: ThreadPoolExecutor = field(
        default_factory=lambda: ThreadPoolExecutor(max_workers=1, thread_name_prefix="rp-command")
    )
    timings: dict[str, float] = field(default_factory=dict)


_current: contextvars.ContextVar[Budget | None] = contextvars.ContextVar("active", default=None)


def remaining(cap: float) -> float:
    active = _current.get()
    if active is None:
        return cap
    left = active.end - time.monotonic()
    if active.stop.is_set() or left <= 0:
        raise Refused("command_deadline", "active budget exhausted")
    return min(left, cap)


def cleanup_seconds() -> float:
    active = _current.get()
    if active is None:
        return GRACE
    return max(0.001, min(GRACE, active.end + GRACE - time.monotonic()))


@contextmanager
def command(seconds: float = 120, *, cleanup: bool = False) -> Iterator[Budget]:
    existing = _current.get()
    if existing and not cleanup:
        remaining(seconds)
        yield existing
        return
    if not math.isfinite(seconds) or not 0 < seconds <= 900:
        raise Refused("invalid_budget", "active seconds must be in (0,900]")
    active = Budget(time.monotonic() + seconds)
    token = _current.set(active)
    try:
        yield active
    finally:
        active.stop.set()
        active.pool.shutdown(wait=False, cancel_futures=True)
        _current.reset(token)


def bounded(fn: Callable[P, T]) -> Callable[P, T]:
    @wraps(fn)
    def call(*args: P.args, **kwargs: P.kwargs) -> T:
        with command(getattr(args[0], "command_seconds", 120)):
            return fn(*args, **kwargs)

    return call


def active_command(fn: Callable[P, Awaitable[T]]) -> Callable[P, Coroutine[Any, Any, T]]:
    @wraps(fn)
    async def call(*args: P.args, **kwargs: P.kwargs) -> T:
        with command(getattr(args[0], "command_seconds", 120)):
            timer = asyncio.timeout(remaining(900))
            try:
                async with timer:
                    result = await fn(*args, **kwargs)
                    remaining(900)
                    return result
            except TimeoutError as exc:
                if not timer.expired():
                    raise
                raise Refused("command_deadline", "active command timed out") from exc

    return call


async def blocking(fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """One connection-owning worker per active command. Cancellation signals SQLite too."""
    with command() as active:
        context = contextvars.copy_context()
        future = asyncio.get_running_loop().run_in_executor(
            active.pool, context.run, partial(fn, *args, **kwargs)
        )
        try:
            result = await asyncio.shield(future)
            remaining(900)
            return result
        except asyncio.CancelledError:
            active.stop.set()
            # Do not release ownership under an in-flight mutation. SQLite polls stop,
            # file dispatch checks it just before rename. An issued syscall must drain.
            await asyncio.shield(asyncio.gather(future, return_exceptions=True))
            raise


def constrain(db: sqlite3.Connection, limit: int, cap: float = 5) -> None:
    db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, limit)
    db.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 256)
    active = _current.get()
    end = time.monotonic() + remaining(cap)

    def interrupt() -> int:
        return int(time.monotonic() >= end or (active is not None and active.stop.is_set()))

    db.set_progress_handler(interrupt, 1000)


@contextmanager
def phase(name: str) -> Iterator[None]:
    start = time.monotonic()
    try:
        yield
    finally:
        current = _current.get()
        if current:
            current.timings[name] = current.timings.get(name, 0) + time.monotonic() - start


def timings() -> dict[str, float]:
    active = _current.get()
    return dict(active.timings) if active else {}
