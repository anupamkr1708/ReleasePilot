"""Online engine snapshots. Restores are permanently observation-only."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import sqlite3
import stat
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from typing import Any, ParamSpec

from .budget import bounded, constrain, remaining
from .errors import Refused
from .remediation import review_text
from .store import SCHEMA, check_owners

DB = "engine.sqlite"
META = "archive.json"
TABLES = {
    "operations",
    "permissions",
    "runs",
    "business",
    "business_events",
    "transitions",
    "verifications",
    "cleanup",
    "custody",
}
MAX_BYTES = 256 * 1024 * 1024
MAX_REVIEWS = 1024
P = ParamSpec("P")
Summary = dict[str, Any]


def _safe(fn: Callable[P, Summary]) -> Callable[P, Summary]:
    @wraps(fn)
    def call(*args: P.args, **kwargs: P.kwargs) -> Summary:
        try:
            return fn(*args, **kwargs)
        except (
            OSError,
            sqlite3.Error,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RecursionError,
        ) as exc:
            raise Refused("archive_invalid", "check permissions, version and integrity") from exc

    return bounded(call)


def _require(ok: bool) -> None:
    if not ok:
        raise Refused("archive_invalid", "invalid archive or destination")


def _private(path: Path, *, directory: bool = False) -> None:
    info = path.lstat()
    _require(
        stat.S_ISDIR(info.st_mode)
        if directory
        else stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= MAX_BYTES
    )
    if sys.platform != "win32":
        _require(info.st_uid == os.getuid() and info.st_mode & 0o077 == 0)


def _sync(path: Path) -> None:
    if sys.platform != "win32":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _publish(directory: Path, dest: Path) -> None:
    remaining(5)
    _sync(directory / "reviews")
    _sync(directory)
    if os.name == "nt":
        directory.rename(dest)
    else:
        # Linux RENAME_NOREPLACE. A racing creator wins, even for empty directories.
        rename = ctypes.CDLL(None, use_errno=True).renameat2
        if rename(-100, os.fsencode(directory), -100, os.fsencode(dest), 1):
            raise OSError(ctypes.get_errno(), "archive publication failed")
    _sync(dest.parent)


@contextmanager
def _stage(source: Path, dest: Path) -> Iterator[Path]:
    _private(source, directory=True)
    _require(not os.path.lexists(dest) and not dest.resolve().is_relative_to(source.resolve()))
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".rp-private-") as tmp:
        directory = Path(tmp) / "sealed"
        directory.mkdir(mode=0o700)
        (directory / "reviews").mkdir(mode=0o700)
        yield directory
        _publish(directory, dest)


def _read(path: Path, destination: Path | None = None) -> Summary:
    _private(path)
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as f:
        while block := f.read(65536):
            remaining(5)
            size += len(block)
            _require(size <= MAX_BYTES)
            digest.update(block)
            if destination:
                with destination.open("ab") as output:
                    output.write(block)
    if destination:
        destination.chmod(0o600)
        _sync(destination)
    return {"bytes": size, "sha256": digest.hexdigest()}


def _write(path: Path, data: bytes) -> None:
    with path.open("xb") as f:
        path.chmod(0o600)
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def _inspect(root: Path) -> tuple[Summary, list[str]]:
    path = root / DB
    _private(path)
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        constrain(db, 4 * 1024 * 1024, 30)
        db.execute("PRAGMA trusted_schema=OFF")
        _require(db.execute("PRAGMA user_version").fetchone() == (SCHEMA,))
        objects = db.execute("SELECT type,name FROM sqlite_master WHERE type!='index' LIMIT 16")
        _require({name for kind, name in objects if kind == "table" and name != "sqlite_sequence"} == TABLES)
        _require(not db.execute("SELECT 1 FROM sqlite_master WHERE type IN ('trigger','view')").fetchone())
        _require(db.execute("SELECT id,archived FROM custody LIMIT 2").fetchall() == [(1, 1)])
        _require(db.execute("PRAGMA integrity_check(1)").fetchone() == ("ok",))
        check_owners(db)
        counts = {n: db.execute(f"SELECT count(*) FROM {n}").fetchone()[0] for n in sorted(TABLES)}
        reviews = set()
        for (body,) in db.execute("SELECT body FROM operations"):
            remaining(5)
            address = json.loads(body)["plan"]["review_sha256"]
            _require(isinstance(address, str) and len(address) == 64)
            reviews.add(address)
            _require(len(reviews) <= MAX_REVIEWS)
    return counts, sorted(reviews)


def _describe_archive(root: Path, source: Path | None = None) -> Summary:
    counts, addresses = _inspect(root)
    files = {DB: _read(root / DB)}
    size = files[DB]["bytes"]
    _private(root / "reviews", directory=True)
    for address in addresses:
        remaining(5)
        data = review_text(source or root, address).encode()
        size += len(data)
        _require(size <= MAX_BYTES)
        name = f"reviews/{address}.diff"
        if source:
            _write(root / name, data)
        files[name] = _read(root / name)
        _require(files[name]["sha256"] == address)
    for i, x in enumerate((root / "reviews").iterdir()):
        _require(i < MAX_REVIEWS and f"reviews/{x.name}" in files)
    return dict(counts=counts, files=files, bytes=size, schema=SCHEMA, format="releasepilot.backup/1")


def _encode(value: Summary) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _validate(root: Path) -> Summary:
    _private(root, directory=True)
    for x in root.iterdir():
        _require(x.name in {META, DB, "reviews"})
    path = root / META
    _private(path)
    _require(path.stat().st_size <= 512 * 1024)
    raw = path.read_bytes()
    meta = json.loads(raw)
    at = datetime.fromisoformat(meta["snapshot_utc"])
    _require(at.tzinfo == UTC)
    checked = dict(snapshot_utc=at.isoformat(), **_describe_archive(root))
    _require(raw == _encode(checked))
    return checked


def _summary(meta: Summary) -> Summary:
    return {k: v for k, v in meta.items() if k != "files"} | {"quarantined": True}


@_safe
def backup(source: Path, destination: Path) -> Summary:
    path = source / DB
    _private(path)
    with _stage(source, destination) as root:
        with (
            closing(
                sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=remaining(0.2))
            ) as live,
            closing(sqlite3.connect(root / DB)) as copy,
        ):
            (root / DB).chmod(0o600)
            constrain(live, 4 * 1024 * 1024, 30)
            live.execute("BEGIN")
            before = datetime.now(UTC).isoformat()
            _require(live.execute("PRAGMA user_version").fetchone() == (SCHEMA,))
            _require(live.execute("SELECT archived FROM custody WHERE id=1").fetchone() == (0,))
            page = live.execute("PRAGMA page_size").fetchone()[0]

            def progress(status: int, left: int, total: int) -> None:
                remaining(5)
                _require(total * page <= MAX_BYTES)

            live.backup(copy, pages=128, progress=progress, sleep=0.05)
            live.rollback()
            constrain(copy, 4 * 1024 * 1024, 30)
            copy.execute("PRAGMA journal_mode=DELETE")
            copy.execute("UPDATE custody SET archived=1")
            copy.commit()
        meta = dict(snapshot_utc=before, **_describe_archive(root, source))
        _write(root / META, _encode(meta))
        _validate(root)
    return _summary(meta)


@_safe
def verify(source: Path) -> Summary:
    return _summary(_validate(source))


@_safe
def restore(source: Path, destination: Path) -> Summary:
    meta = _validate(source)
    with _stage(source, destination) as root:
        for name, item in meta["files"].items():
            _require(_read(source / name, root / name) == item)
        _require(_describe_archive(root) == {k: v for k, v in meta.items() if k != "snapshot_utc"})
    return _summary(meta)
