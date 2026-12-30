"""Read-only local semantic selection pilot over the frozen P3.1 development roster.

    python -m scripts.local_selection plan
    python -m scripts.local_selection run --runtime LLAMA_SERVER --model WEIGHTS --out NEW_DIR [--reverse]
    python -m scripts.local_selection inspect RUN_DIR

Never starts an application, a browser, a grant or an engine. Never reads label contents.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import signal
import sys
from pathlib import Path
from typing import Any

from releasepilot.local.config import Config, load_config, sha256_file
from releasepilot.local.journal import Journal, read
from releasepilot.local.resources import Sampler
from releasepilot.local.runner import Row, prepare, run_pass
from releasepilot.local.runtime import OPTIONAL_FLAGS, LocalError, Server, inspect_runtime
from releasepilot.local.scoring import operations
from releasepilot.local.selection import Protocol, load_protocol
from releasepilot.local.smoke import host_refusal
from scripts import p31_protocol as semantic

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "eval/local"
FREEZE = DATA / "freeze.json"


def fingerprints() -> dict[str, str]:
    files = [DATA / "protocol.json", DATA / "runtime.json", Path(__file__), ROOT / "scripts/local_score.py"]
    files += sorted((ROOT / "releasepilot/local").glob("*.py"))
    found = {p.resolve().relative_to(ROOT).as_posix(): sha256_file(p) for p in files}
    # Chains the P3.1 freeze: dataset, labels digest, planner prompt, parser, graph and lockfiles.
    found["p31_freeze"] = semantic.check()
    return found


def check() -> str:
    data = FREEZE.read_bytes()
    if json.loads(data) != fingerprints():
        raise LocalError("freeze_drift", "eval/local/freeze.json does not match the source tree")
    return hashlib.sha256(data).hexdigest()


def roster() -> list[Row]:
    """All 36 manifest rows. The category and fault control fields are deliberately not carried."""
    out = []
    for case in semantic.manifest().cases:
        path, catalog = semantic.static(case)
        out.append(Row(case.key, case.group, path, catalog, case.goal))
    return out


def reviewed() -> tuple[Config, Protocol]:
    return load_config(DATA / "runtime.json"), load_protocol(DATA / "protocol.json")


def plan_report() -> dict[str, Any]:
    config, protocol = reviewed()
    freeze = check()
    limits = semantic.manifest().planning
    prepared = asyncio.run(prepare(roster(), protocol, limits))
    return {
        "schema": "rp.local.plan.v1",
        "freeze": freeze,
        "eligible": [p.row.key for p in prepared if p.eligible],
        "controls": sum(not p.eligible for p in prepared),
        "max_attempts_per_pass": protocol.max_attempts,
        "max_requested_output_tokens_per_pass": protocol.max_requested_output_tokens,
        "request_seconds": config.limits.request_seconds,
        "model_sha256": config.model.sha256,
        "inference_performed": False,
    }


def run(binary: Path, model: Path, out: Path, *, reverse: bool) -> str:
    config, protocol = reviewed()
    freeze = check()
    refusal = host_refusal(config)
    if refusal:
        raise LocalError("host_not_ready", refusal)
    runtime = inspect_runtime(binary, sha256_file)
    model_sha = sha256_file(model)
    pinned = model_sha == config.model.sha256 and runtime.commit.startswith(config.runtime.commit)
    if not pinned:
        print(
            "warning: unpinned model or runtime; this run will not produce quality metrics", file=sys.stderr
        )
    journal = Journal(out)
    server = Server(
        runtime,
        model,
        context=config.server.context,
        threads=config.server.threads,
        log=out / "server.log",
        startup_seconds=config.limits.startup_seconds,
    )
    header = {
        "schema": "rp.local.run.v1",
        "freeze": freeze,
        "adviser": "llama.cpp-local",
        # The frozen Plan contract has no value for a local model and reports "controlled".
        "plan_source_note": "plan.source reads controlled; this journal is the source of truth",
        "runtime": {
            "version": runtime.version,
            "commit": runtime.commit,
            "sha256": runtime.sha256,
            "optional_flags": sorted(set(OPTIONAL_FLAGS) & runtime.flags),
        },
        "model": {"name": model.name, "sha256": model_sha, "bytes": model.stat().st_size},
        "server": config.server.model_dump(),
        "limits": config.limits.model_dump(),
    }
    try:
        with Sampler(config.limits.memory_floor_mib) as sampler:
            return asyncio.run(
                run_pass(
                    roster(),
                    config=config,
                    protocol=protocol,
                    reverse=reverse,
                    server=server,
                    journal=journal,
                    sampler=sampler,
                    header=header,
                )
            )
    finally:
        server.stop()
        journal.close()


def inspect(directory: Path) -> dict[str, Any]:
    """Operational summary of a run without reading any label."""
    records, torn = read(directory)
    if not records:
        raise LocalError("empty_run", str(directory))
    head = records[0]
    return {
        "direction": head["direction"],
        "freeze": head["freeze"],
        "model": head["model"],
        "runtime_commit": head["runtime"]["commit"],
        "torn_final_record": torn,
        **operations(records),
    }


def _terminate(*_: object) -> None:
    # Reuse the Ctrl-C path so asyncio cancels the pass and the server is stopped in order.
    signal.raise_signal(signal.SIGINT)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("plan", help="verify the freeze and print the roster and budget; no inference")
    runner = commands.add_parser("run")
    runner.add_argument("--runtime", type=Path, required=True)
    runner.add_argument("--model", type=Path, required=True)
    runner.add_argument("--out", type=Path, required=True)
    runner.add_argument("--reverse", action="store_true", help="opposite order, fresh aliases, own budget")
    commands.add_parser("inspect").add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "plan":
            print(json.dumps(plan_report(), indent=2))
            return 0
        if args.command == "inspect":
            print(json.dumps(inspect(args.directory), indent=2))
            return 0
        previous = signal.signal(signal.SIGTERM, _terminate)
        try:
            status = run(args.runtime, args.model, args.out, reverse=args.reverse)
        finally:
            signal.signal(signal.SIGTERM, previous)
    except (LocalError, OSError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("interrupted; the journal keeps what finished", file=sys.stderr)
        return 130
    print(json.dumps({"status": status, "out": str(args.out)}))
    return 0 if status == "complete" else 3


if __name__ == "__main__":
    raise SystemExit(main())
