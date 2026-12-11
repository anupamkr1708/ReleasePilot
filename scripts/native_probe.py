"""Browser integration probe with the real app on loopback, without Nginx/Docker."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "target-app/backend"))


def serve():
    from app import app
    from fastapi.staticfiles import StaticFiles
    import uvicorn

    app.mount(
        "/",
        StaticFiles(directory=ROOT / "target-app/frontend", html=True),
        name="frontend",
    )
    uvicorn.run(app, host="127.0.0.1", port=8765, access_log=False, log_level="error")


async def check():
    from releasepilot.browser import journey
    from releasepilot.core import BUG, PRICE

    if PRICE.read_text() != BUG:
        raise SystemExit("Native probe requires the seeded source")
    with tempfile.TemporaryDirectory() as tmp:
        proc = subprocess.Popen(
            [sys.executable, __file__, "serve"],
            env={**os.environ, "QUOTE_DB": str(Path(tmp) / "quotes.sqlite")},
        )
        try:
            for _ in range(60):
                if proc.poll() is not None:
                    raise RuntimeError("Native target failed to start; check port 8765")
                try:
                    with urlopen("http://127.0.0.1:8765/api/health", timeout=0.5) as r:
                        if r.status == 200:
                            break
                except OSError:
                    await asyncio.sleep(0.2)
            results = []
            # (journey, page variant, expected classification, quotes this journey must create)
            plan = [
                ("standard", "default", "pass", 1),
                ("member", "default", "functional_regression", 1),
                ("standard", "wording", "pass", 1),
                ("standard", "layout", "pass", 1),
                ("standard-final", "desk", "pass", 1),
                ("member-final", "desk-reorder", "functional_regression", 1),
                ("standard-preview", "desk-wording", "pass", 0),
                ("member-preview", "desk", "functional_regression", 0),
                ("standard-final", "desk-ambiguous", "inconclusive", 0),
            ]
            for customer, variant, _, _ in plan:
                q = await journey(customer, "baseline", variant)
                results.append(
                    {
                        "scenario": customer,
                        "variant": variant,
                        "origin": "live",
                        "deployment": "native_probe",
                        "mode": "baseline",
                        **q,
                    }
                )
                print(
                    json.dumps(
                        {
                            k: results[-1][k]
                            for k in (
                                "scenario",
                                "variant",
                                "classification",
                                "reason",
                                "elapsed_s",
                            )
                        }
                    ),
                    flush=True,
                )
            from releasepilot.core import home, save

            save(home() / "native-probe.json", results)
            import sqlite3

            with sqlite3.connect(Path(tmp) / "quotes.sqlite") as db:
                stored = db.execute("SELECT COUNT(*) FROM quotes").fetchone()[0]
            got = [q["classification"] for q in results]
            want = [p[2] for p in plan]
            made = sum(p[3] for p in plan)
            print(json.dumps({"classifications_match": got == want, "quotes_stored": stored, "quotes_expected": made}))
            if got != want or stored != made:
                raise SystemExit(1)
        finally:
            proc.terminate()
            proc.wait(timeout=10)


if __name__ == "__main__":
    if sys.argv[1:] == ["serve"]:
        serve()
    else:
        asyncio.run(check())
