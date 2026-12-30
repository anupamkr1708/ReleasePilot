"""Append-only JSON lines, flushed to disk per record and hash chained.

The chain exposes truncation in the middle and accidental edits. It does not authenticate the file:
whoever can write the directory can rebuild it.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from pathlib import Path
from typing import Any

from .runtime import LocalError

NAME = "events.jsonl"


def _line(record: dict[str, Any]) -> bytes:
    return json.dumps(record, sort_keys=True, separators=(",", ":")).encode() + b"\n"


class Journal:
    def __init__(self, directory: Path):
        """`directory` must not exist, so two runs can never share or overwrite evidence."""
        directory.mkdir(mode=0o700, parents=False, exist_ok=False)
        self.path = directory / NAME
        self._fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
        self._lock = threading.Lock()
        self._seq, self._previous = 0, ""

    def append(self, kind: str, **fields: Any) -> None:
        with self._lock:
            data = _line({"seq": self._seq, "previous": self._previous, "kind": kind, **fields})
            if os.write(self._fd, data) != len(data):
                raise LocalError("journal_write")
            os.fsync(self._fd)
            self._seq += 1
            self._previous = hashlib.sha256(data).hexdigest()

    def close(self) -> None:
        os.close(self._fd)


def read(directory: Path) -> tuple[list[dict[str, Any]], bool]:
    """Verified records and whether a torn final line was dropped."""
    lines = (directory / NAME).read_bytes().split(b"\n")
    torn = lines.pop() != b""
    records, previous = [], ""
    for number, raw in enumerate(lines):
        try:
            record = json.loads(raw)
        except ValueError:
            raise LocalError("journal_corrupt", f"line {number + 1}") from None
        if record.get("seq") != number or record.get("previous") != previous:
            raise LocalError("journal_corrupt", f"chain breaks at line {number + 1}")
        previous = hashlib.sha256(raw + b"\n").hexdigest()
        records.append(record)
    return records, torn
