"""Read-only discovery of a usable runtime and model. Writes nothing and downloads nothing."""

from __future__ import annotations

import importlib.util
import os
import platform
import shutil
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

from .config import Config, sha256_file
from .resources import competing_processes, memory
from .runtime import LocalError, inspect_runtime

RUNTIME_LOCATIONS = ("rp-runtime/bin/llama-server",)
MODEL_ROOTS = (
    "models",
    ".cache/llama.cpp",
    ".cache/huggingface/hub",
)
SKIP = {".git", "node_modules", "datasets", "__pycache__"}


def host(home: Path) -> dict[str, Any]:
    try:
        cpuinfo = Path("/proc/cpuinfo").read_text()
    except OSError:
        cpuinfo = ""
    flags = next(
        (line.split(":")[1].split() for line in cpuinfo.splitlines() if line.startswith("flags")), []
    )
    model = next(
        (line.split(":", 1)[1].strip() for line in cpuinfo.splitlines() if line.startswith("model name")), ""
    )
    disks = {
        name: shutil.disk_usage(path).free // (1 << 20)
        for name, path in (("home", home), ("windows_c", Path("/mnt/c")))
        if path.is_dir()
    }
    return {
        "system": platform.system(),
        "kernel": platform.release(),
        "wsl": "microsoft" in platform.release().lower(),
        "cpu": model,
        "cpu_flags": {name: name in flags for name in ("avx", "avx2", "fma", "f16c")},
        "logical_cpus": os.cpu_count(),
        "memory_mib": memory(),
        "disk_free_mib": disks,
    }


def walk(root: Path, depth: int = 7) -> Iterator[Path]:
    """Bounded walk for *.gguf. Directory links are not followed; model file links are."""
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.suffix == ".gguf" and entry.is_file():
            yield entry
        elif depth > 0 and entry.name not in SKIP and entry.is_dir() and not entry.is_symlink():
            yield from walk(entry, depth - 1)


def models(config: Config, roots: Sequence[Path]) -> list[dict[str, Any]]:
    """Hash only files that could be the pinned weights. Vocabulary files are not weights."""
    found = []
    seen: set[Path] = set()
    for path in (p for root in roots for p in walk(root)):
        real = path.resolve()
        if real in seen:
            continue
        seen.add(real)
        size = real.stat().st_size
        kind = "vocabulary_only" if path.name.startswith("ggml-vocab") else "weights_candidate"
        row: dict[str, Any] = {"path": str(path), "bytes": size, "kind": kind, "pinned": False}
        if kind == "weights_candidate" and (size == config.model.bytes or path.name == config.model.file):
            row["sha256"] = sha256_file(real)
            row["pinned"] = row["sha256"] == config.model.sha256
        found.append(row)
    return found


def runtimes(config: Config, candidates: Sequence[Path]) -> list[dict[str, Any]]:
    found = []
    seen: set[Path] = set()
    for path in candidates:
        if not path.is_file() or path.resolve() in seen:
            continue
        seen.add(path.resolve())
        try:
            runtime = inspect_runtime(path, sha256_file)
        except LocalError as exc:
            found.append({"path": str(path), "usable": False, "problem": str(exc)})
            continue
        found.append(
            {
                "path": str(path),
                "usable": not runtime.missing,
                "version": runtime.version,
                "commit": runtime.commit,
                "pinned_commit": runtime.commit.startswith(config.runtime.commit),
                "sha256": runtime.sha256,
                "missing_flags": list(runtime.missing),
            }
        )
    return found


def preflight(
    config: Config, home: Path, *, runtime: Path | None = None, model: Path | None = None
) -> dict[str, Any]:
    """`ready` needs a usable pinned-commit runtime, verified weights, free memory and an idle host."""
    on_path = shutil.which("llama-server")
    candidates = [runtime] if runtime else [home / p for p in RUNTIME_LOCATIONS]
    if not runtime and on_path:
        candidates.append(Path(on_path))
    found_runtimes = runtimes(config, candidates)
    if model:
        real = model.resolve()
        digest = sha256_file(real) if real.is_file() else ""
        found_models = [{"path": str(model), "pinned": digest == config.model.sha256, "sha256": digest}]
    else:
        found_models = models(config, [home / p for p in MODEL_ROOTS])
    facts = host(home)
    busy = competing_processes()
    checks = {
        "linux": facts["system"] == "Linux",
        "runtime": any(r["usable"] and r.get("pinned_commit") for r in found_runtimes),
        "model": any(m["pinned"] for m in found_models),
        "memory": facts["memory_mib"]["available"] >= config.limits.memory_start_mib,
        "idle": not busy,
    }
    spec = importlib.util.find_spec("llama_cpp")
    return {
        "schema": "rp.local.preflight.v1",
        "ready": all(checks.values()),
        "checks": checks,
        "host": facts,
        "runtimes": found_runtimes,
        "models": found_models,
        "python_bindings": [spec.origin] if spec and spec.origin else [],
        "competing_processes": [{"pid": pid, "name": name} for pid, name in busy],
    }
