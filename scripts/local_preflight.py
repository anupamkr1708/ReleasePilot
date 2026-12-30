"""Read-only check for a local runtime and model. Exit 0 when ready, 3 when not."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from releasepilot.local.config import load_config
from releasepilot.local.preflight import preflight

CONFIG = Path(__file__).resolve().parents[1] / "eval/local/runtime.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, help="llama-server to inspect instead of the usual places")
    parser.add_argument("--model", type=Path, help="GGUF file to verify instead of searching")
    args = parser.parse_args(argv)
    report = preflight(load_config(CONFIG), Path.home(), runtime=args.runtime, model=args.model)
    print(json.dumps(report, indent=2))
    return 0 if report["ready"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
