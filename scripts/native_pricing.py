"""Exercise real CLI pause/resume and source correction in a disposable checkout only."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import socket
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from releasepilot.core import BUG, PRICE


def main():
    if sys.argv[1:] != ["--reviewed-disposable-checkout"] or PRICE.read_text() != BUG:
        raise SystemExit(
            "Requires the seeded disposable checkout and --reviewed-disposable-checkout"
        )
    with tempfile.TemporaryDirectory() as tmp:
        env = {
            **os.environ,
            "RP_STATE": str(Path(tmp) / "state"),
            "QUOTE_DB": str(Path(tmp) / "quotes.sqlite"),
        }

        def cli(*args):
            return subprocess.check_output(
                [sys.executable, "-m", "releasepilot.cli", *args],
                env=env,
                cwd=ROOT,
                text=True,
                timeout=180,
            ).strip()

        processes = []
        try:
            for port in (8765, 8766):
                with socket.socket() as s:
                    s.bind(("127.0.0.1", port))
            for args in (
                [str(ROOT / "scripts/native_probe.py"), "serve"],
                ["-m", "releasepilot.devops"],
            ):
                processes.append(
                    subprocess.Popen([sys.executable, *args], env=env, cwd=ROOT)
                )
            for _ in range(75):
                if any(p.poll() is not None for p in processes):
                    raise RuntimeError("Local service exited")
                try:
                    with urlopen(
                        "http://127.0.0.1:8765/api/health", timeout=1
                    ), socket.create_connection(("127.0.0.1", 8766), 1):
                        break
                except OSError:
                    time.sleep(0.2)
            rid = cli("run", "member", "--id-only")
            doc = json.loads(cli("show", rid))
            assert (
                doc["approval"] == "pending"
                and doc["qa"]["classification"] == "functional_regression"
            ), doc
            diff = (Path(env["RP_STATE"]) / "runs" / rid / "display.diff").read_text()
            print(diff, flush=True)
            assert "-  return 100;" in diff and "+  return quote.amount;" in diff
            cli("approve", rid)
            doc = json.loads(cli("show", rid))
            assert (
                doc["recovery"] == "succeeded"
                and doc["verification"]["observed"]["displayed"] == 90
            ), doc
            cli("approve", rid)
            print(
                json.dumps(
                    {
                        "deployment": "native",
                        "before": doc["qa"]["observed"],
                        "after": doc["verification"]["observed"],
                        "recovery": doc["recovery"],
                    }
                ),
                flush=True,
            )
            from releasepilot.core import home, save

            save(home() / "native-pricing-example.json", {"deployment":"native_probe", "reviewed_diff":diff, "report":doc})
        finally:
            for p in processes:
                p.terminate()
            for p in processes:
                p.wait(timeout=10)
            from releasepilot.repair import FIX

            if PRICE.read_text() == FIX:
                cli("reset-display")


if __name__ == "__main__":
    main()
