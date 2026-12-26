"""Private state directory and atomic writes. No application or target configuration."""

import json
import os
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]


def home() -> Path:
    p = Path(os.environ.get("RP_STATE", ROOT / ".rp")).resolve()
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    return p


def atomic(path: Path, data: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        f.write(data.encode())
        f.flush()
        os.fsync(f.fileno())
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def save(path: Path, obj: Any) -> None:
    atomic(path, json.dumps(obj, indent=2, ensure_ascii=True) + "\n")
