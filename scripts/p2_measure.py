"""Sequential paired P1/P2 profiler. Run from the candidate checkout."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

PROC = Path("/proc")
LINUX = sys.platform == "linux"
INTERVAL = 0.1
WORKLOAD = "stock-defect"


def identity(pid: int) -> str | None:
    try:
        fields = (PROC / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
        return None if fields[0] == "Z" else fields[19]
    except (OSError, IndexError, UnicodeError):
        return None


class Sample:
    """Follow seen descendants even after reparenting. Keep only aggregate peaks."""

    def __init__(self) -> None:
        self.root = os.getpid()
        self.seen = {self.root: identity(self.root)}
        self.peaks = {"rss_kib": 0, "swap_kib": 0, "children": 0, "fds": 0}
        self.n = 0
        self.missed = 0
        self.stop = threading.Event()

    def tick(self) -> int:
        queue = list(self.seen)
        live = set()
        rss = swap = fds = 0
        while queue:
            pid = queue.pop()
            token = identity(pid)
            if not token or pid in live or token != self.seen[pid]:
                continue
            live.add(pid)
            d = PROC / str(pid)
            try:
                for task in (d / "task").iterdir():
                    for raw in (task / "children").read_text().split():
                        child = int(raw)
                        birth = identity(child)
                        if birth and child not in live:
                            self.seen[child] = birth
                            queue.append(child)
                for line in (d / "status").read_text().splitlines():
                    if line.startswith("VmRSS:"):
                        rss += int(line.split()[1])
                    if line.startswith("VmSwap:"):
                        swap += int(line.split()[1])
                fds += len(list((d / "fd").iterdir()))
            except (OSError, UnicodeError):
                self.missed += 1
        children = len(live - {self.root})
        for key, value in zip(self.peaks, (rss, swap, children, fds), strict=True):
            self.peaks[key] = max(self.peaks[key], value)
        self.n += 1
        return children

    def watch(self) -> None:
        while not self.stop.wait(INTERVAL):
            self.tick()


def descriptors() -> int | None:
    return len(list((PROC / "self/fd").iterdir())) if LINUX else None


def phases(row: dict[str, Any]) -> dict[str, list[float]]:
    child = row["future"]
    if not child or row["issues"] or child["issues"] or row["recovery"] != "failed":
        raise ValueError("workload oracle failed")
    result: dict[str, list[float]] = {}
    for case in (row, child):
        for p in case["phases"]:
            if p["dispatches"] != int(p["phase"] == "initial") or p["mutated"] != (p["phase"] == "initial"):
                raise ValueError("unexpected side effect")
            result.setdefault(p["phase"], []).append(p["seconds"])
    if len(result["initial"]) != 2 or len(result["reverify"]) != 10:
        raise ValueError("incomplete workload")
    return result


async def trial(root: Path, offline: bool) -> dict[str, Any]:
    import scripts.evaluate_p0 as suite
    from releasepilot.engine.store import Store

    closes = []
    original = suite.target

    @contextmanager
    def timed(*a, **kw):
        with original(*a, **kw) as t:
            yield t
            before = time.perf_counter()
        closes.append(time.perf_counter() - before)

    suite.target = timed
    sampler = Sample()
    thread = threading.Thread(target=sampler.watch)
    before_fd = descriptors()
    if LINUX:
        sampler.tick()
        thread.start()
    cpu = time.process_time()
    start = time.perf_counter()
    try:
        row = await suite.measure(WORKLOAD, suite.CASES[WORKLOAD], root, offline)
    finally:
        sampler.stop.set()
        suite.target = original
        if LINUX:
            thread.join(2)
            if thread.is_alive():
                raise RuntimeError("sampler did not drain")
    elapsed = time.perf_counter() - start
    used = time.process_time() - cpu
    peak = tree = left = None
    if LINUX:
        import resource

        deadline = time.monotonic() + 2
        while (left := sampler.tick()) and time.monotonic() < deadline:
            await asyncio.sleep(INTERVAL)
        if left or sampler.n < 3 or (not offline and not sampler.peaks["children"]):
            raise RuntimeError("incomplete descendant cleanup or sampling")
        tree = {
            **sampler.peaks,
            "samples": sampler.n,
            "incomplete_reads": sampler.missed,
            "interval_s": INTERVAL,
            "seen": len(sampler.seen) - 1,
        }
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    after_fd = descriptors()
    if before_fd is not None and after_fd is not None and after_fd > before_fd + 4:
        raise RuntimeError("descriptor growth exceeds allowance")
    return dict(
        elapsed_s=elapsed,
        cpu_s=used,
        runner_peak_kib=peak,
        tree=tree,
        children_after_grace=left,
        fd_before=before_fd,
        fd_after=after_fd,
        target_teardown_s=closes,
        phases_s=phases(row),
        startup_s=row["startup_s"],
        detail_s=Store(root / "state").run(row["run_id"])["record"].get("phase_seconds"),
    )


async def child(root: Path, offline: bool) -> None:
    sys.path.insert(0, str(root.resolve()))
    import releasepilot

    if Path(releasepilot.__file__).resolve().parents[1] != root.resolve():
        raise RuntimeError("wrong interpreter path")
    rows = []
    for temperature in ("cold", "warm"):
        with tempfile.TemporaryDirectory() as d:
            os.environ["RP_STATE"] = str(Path(d) / "private")
            rows.append(dict(condition=temperature, **await trial(Path(d), offline)))
    print(json.dumps(rows))


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    result = {}
    for variant in ("parent", "candidate"):
        for condition in ("cold", "warm"):
            group = [r for r in rows if r["variant"] == variant and r["condition"] == condition]
            if sorted(r["pair"] for r in group) != [1, 2, 3]:
                raise ValueError("missing or repeated pair")
            stats = {}
            for field in ("elapsed_s", "cpu_s", "initial", "reverify", "target_teardown_s"):
                values = sorted(
                    v
                    for r in group
                    for v in (
                        r["phases_s"][field]
                        if field in ("initial", "reverify")
                        else r[field]
                        if field == "target_teardown_s"
                        else [r[field]]
                    )
                )
                stats[field] = dict(
                    n=len(values),
                    median=statistics.median(values),
                    p95=values[math.ceil(0.95 * len(values)) - 1],
                    variance=statistics.variance(values),
                )
            result[f"{variant}-{condition}"] = stats
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--parent", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--child", type=Path)
    parser.add_argument("--offline", action="store_true")
    a = parser.parse_args()
    if a.child:
        asyncio.run(child(a.child, a.offline))
        return
    if not a.out or not a.parent:
        parser.error("need --out and --parent")
    roots = [("parent", a.parent.resolve()), ("candidate", Path(__file__).resolve().parents[1])]
    rows = []
    for pair in range(1, 4):
        for variant, root in roots if pair % 2 else reversed(roots):
            args = [sys.executable, str(Path(__file__).resolve()), "--child", str(root)]
            if a.offline:
                args.append("--offline")
            with subprocess.Popen(args, cwd=root, start_new_session=LINUX, stdout=subprocess.PIPE) as proc:
                try:
                    data, _ = proc.communicate(timeout=480)
                except BaseException:
                    if LINUX and proc.poll() is None:
                        os.killpg(proc.pid, signal.SIGKILL)
                    else:
                        proc.kill()
                    proc.wait(timeout=5)
                    raise
                if proc.returncode:
                    raise RuntimeError("paired child failed")
            for row in json.loads(data):
                rows.append(dict(pair=pair, variant=variant, **row))
            print(pair, variant, flush=True)
    report = dict(
        schema="releasepilot.paired/1", workload=WORKLOAD, offline=a.offline, rows=rows, stats=summarize(rows)
    )
    with a.out.open("x", encoding="utf-8") as f:
        json.dump(report, f, indent=2, allow_nan=False)


if __name__ == "__main__":
    main()
