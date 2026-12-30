"""Load a model once, send two neutral requests, shut down. Exit 0 when within limits, 3 otherwise."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from releasepilot.local.config import load_config
from releasepilot.local.runtime import LocalError
from releasepilot.local.smoke import smoke

CONFIG = Path(__file__).resolve().parents[1] / "eval/local/runtime.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True, help="new directory for smoke.json and server.log")
    args = parser.parse_args(argv)
    try:
        report = smoke(load_config(CONFIG), args.runtime, args.model, args.out)
    except (LocalError, OSError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
