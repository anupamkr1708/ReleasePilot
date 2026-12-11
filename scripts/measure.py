#!/usr/bin/env python3
"""Sample memory while one command runs. Standard library only.

    .venv/bin/python scripts/measure.py --interval 2 -- bash scripts/qa run member --mode agent

Four series are recorded SEPARATELY. They overlap, so never add them:
  vm          the WSL VM as the guest sees it: MemTotal - MemAvailable, plus swap used.
              This already includes container memory and every QA process.
  containers  `docker stats` memory per container (cgroup working set, includes cache).
              Compose limits of 192 MB / 64 MB apply to these, nothing else.
  tree        the command's process tree (python, node MCP server, chromium): summed
              PSS (shared pages split fairly; the honest sum) and summed RSS (counts
              shared pages once per process; an upper bound).
  windows     optional (--windows): Windows-side vmmem working set via powershell.exe.
              It includes the whole VM, so it is the closest to what Windows loses.

Peaks reported are the maximum of the SAMPLES. A spike between two samples is missed.
`docker stats --no-stream` itself takes about a second, so the achieved interval can be
longer than requested; it is recorded per sample.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

UNITS = {"b": 1, "kib": 1024, "kb": 1000, "mib": 1024**2, "mb": 1000**2, "gib": 1024**3, "gb": 1000**3}


def parse_bytes(text):
    m = re.fullmatch(r"\s*([0-9.]+)\s*([A-Za-z]+)\s*", text)
    if not m or m[2].lower() not in UNITS:
        raise ValueError(f"unrecognised size: {text!r}")
    return int(float(m[1]) * UNITS[m[2].lower()])


def read_meminfo(path="/proc/meminfo"):
    values = {}
    for line in Path(path).read_text().splitlines():
        key, _, rest = line.partition(":")
        values[key] = int(rest.split()[0]) * 1024  # kB -> bytes
    return {
        "mem_total": values["MemTotal"],
        "mem_used": values["MemTotal"] - values["MemAvailable"],
        "swap_total": values.get("SwapTotal", 0),
        "swap_used": values.get("SwapTotal", 0) - values.get("SwapFree", 0),
    }


def descendants(root_pid, proc="/proc"):
    children = {}
    for entry in os.listdir(proc):
        if entry.isdigit():
            try:
                stat = Path(proc, entry, "stat").read_text()
                ppid = int(stat.rsplit(")", 1)[1].split()[1])
                children.setdefault(ppid, []).append(int(entry))
            except (OSError, ValueError, IndexError):
                continue
    found, stack = [], [root_pid]
    while stack:
        pid = stack.pop()
        found.append(pid)
        stack.extend(children.get(pid, []))
    return found


def read_process(pid, proc="/proc"):
    rss = pss = 0
    try:
        for line in Path(proc, str(pid), "status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                rss = int(line.split()[1]) * 1024
        rollup = Path(proc, str(pid), "smaps_rollup")
        if rollup.exists():
            for line in rollup.read_text().splitlines():
                if line.startswith("Pss:"):
                    pss = int(line.split()[1]) * 1024
    except OSError:
        return None  # process exited, or smaps_rollup is not readable (other uid)
    return rss, pss


def sample_tree(root_pid):
    rss = pss = procs = unreadable = 0
    for pid in descendants(root_pid):
        got = read_process(pid)
        if got is None:
            unreadable += 1
            continue
        procs += 1
        rss += got[0]
        pss += got[1]
    return {"processes": procs, "unreadable": unreadable, "rss_bytes": rss, "pss_bytes": pss}


def docker_cmd():
    probe = ["docker", "--host", "unix:///var/run/docker.sock"]
    if os.access("/var/run/docker.sock", os.W_OK):
        return probe
    return ["sudo", "-n"] + probe


def sample_containers(project):
    out = subprocess.run(
        docker_cmd() + ["stats", "--no-stream", "--format", "{{json .}}"],
        capture_output=True, text=True, timeout=30, check=True,
    ).stdout
    rows = []
    for line in out.splitlines():
        item = json.loads(line)
        if project in item.get("Name", ""):
            used, _, limit = item["MemUsage"].partition("/")
            rows.append({"name": item["Name"], "bytes": parse_bytes(used), "limit_bytes": parse_bytes(limit)})
    return rows


def sample_windows():
    ps = shutil.which("powershell.exe")
    if not ps:
        return None
    cmd = "(Get-Process vmmem,vmmemWSL -ErrorAction SilentlyContinue | Measure-Object WorkingSet64 -Sum).Sum"
    try:
        out = subprocess.run([ps, "-NoProfile", "-Command", cmd], capture_output=True, text=True, timeout=10).stdout.strip()
        return int(out) if out else None
    except (subprocess.SubprocessError, ValueError):
        return None


def mib(n):
    return None if n is None else round(n / 1024**2, 1)


def summarize(samples, elapsed, requested):
    def peak(values):
        values = [v for v in values if v is not None]
        return max(values) if values else None

    gaps = [b["t_s"] - a["t_s"] for a, b in zip(samples, samples[1:])]
    return {
        "elapsed_s": round(elapsed, 3),
        "samples": len(samples),
        "interval_requested_s": requested,
        "interval_achieved_mean_s": round(sum(gaps) / len(gaps), 3) if gaps else None,
        "peaks_are": "maximum of sampled values; spikes between samples are not observed",
        "vm_used_mib_peak": mib(peak(s["vm"]["mem_used"] for s in samples)),
        "vm_swap_used_mib_peak": mib(peak(s["vm"]["swap_used"] for s in samples)),
        "containers_mib_peak_per_container": {
            name: mib(peak(c["bytes"] for s in samples for c in s["containers"] if c["name"] == name))
            for name in sorted({c["name"] for s in samples for c in s["containers"]})
        },
        # Only samples that actually saw containers count; no sample means "not measured", never 0.
        "containers_mib_peak_sum_at_one_sample": mib(
            peak(sum(c["bytes"] for c in s["containers"]) for s in samples if s["containers"])
        ),
        "tree_pss_mib_peak": mib(peak(s["tree"]["pss_bytes"] for s in samples)),
        "tree_rss_mib_peak_upper_bound": mib(peak(s["tree"]["rss_bytes"] for s in samples)),
        "windows_vmmem_mib_peak": mib(peak(s.get("windows_bytes") for s in samples)),
        "do_not_add": "vm already includes containers and the process tree; windows includes the whole VM.",
    }


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--interval", type=float, default=2.0)
    p.add_argument("--project", default="releasepilot")
    p.add_argument("--no-docker", action="store_true")
    p.add_argument("--windows", action="store_true", help="also sample Windows vmmem via powershell.exe")
    p.add_argument("--out", default=None)
    p.add_argument("command", nargs=argparse.REMAINDER)
    a = p.parse_args(argv)
    command = a.command[1:] if a.command[:1] == ["--"] else a.command
    if not command:
        p.error("give a command after --")
    child = subprocess.Popen(command)
    began, samples = time.monotonic(), []
    while True:
        done = child.poll() is not None
        t = time.monotonic() - began
        containers = []
        if not a.no_docker:
            try:
                containers = sample_containers(a.project)
            except (subprocess.SubprocessError, OSError, ValueError) as exc:
                print(f"docker stats unavailable: {type(exc).__name__}", file=sys.stderr)
                a.no_docker = True
        entry = {"t_s": round(t, 3), "vm": read_meminfo(), "containers": containers, "tree": sample_tree(child.pid)}
        if a.windows:
            entry["windows_bytes"] = sample_windows()
        samples.append(entry)
        if done:
            break
        time.sleep(max(0.0, a.interval - (time.monotonic() - began - t)))
    elapsed = time.monotonic() - began
    doc = {
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "command": command,
        "exit_code": child.returncode,
        "docker_sampled": not a.no_docker,
        "summary": summarize(samples, elapsed, a.interval),
        "samples": samples,
    }
    out = Path(a.out or Path(os.environ.get("RP_STATE", ".rp")) / "measurements" / f"run-{int(time.time())}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(doc, indent=2) + "\n")
    print(json.dumps(doc["summary"], indent=2))
    print(f"written: {out}")
    return child.returncode


if __name__ == "__main__":
    raise SystemExit(main())
