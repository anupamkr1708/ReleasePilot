"""Score finished pilot journals. This is the only part of the pilot that reads labels.

python -m scripts.local_score FORWARD_DIR [--reverse REVERSE_DIR] [--out NEW_FILE]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from releasepilot.local.journal import read
from releasepilot.local.runtime import LocalError
from releasepilot.local.scoring import score
from releasepilot.local.smoke import write_new
from scripts import local_selection as pilot
from scripts import p31_protocol as semantic


def load(directory: Path, direction: str, freeze: str) -> list[dict[str, Any]]:
    records, _ = read(directory)
    if not records or records[0]["kind"] != "run" or records[0]["direction"] != direction:
        raise LocalError("wrong_run", f"{directory} is not a {direction} run")
    if records[0]["freeze"] != freeze:
        raise LocalError("freeze_drift", f"{directory} was produced by different sources")
    return records


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("forward", type=Path)
    parser.add_argument("--reverse", type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        freeze = pilot.check()
        config, protocol = pilot.reviewed()
        forward = load(args.forward, "forward", freeze)
        reverse = load(args.reverse, "reverse", freeze) if args.reverse else None
        labels = json.loads((semantic.DATA / "labels.json").read_text())
        report = score(forward, labels, config, protocol, reverse)
        if args.out:
            write_new(args.out, report)
    except (LocalError, OSError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
