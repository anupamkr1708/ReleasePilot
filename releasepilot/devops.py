"""Trusted operator process. Only this live MCP server invokes the native engine."""
import json
import re
import subprocess
from pathlib import Path
import httpx
from filelock import FileLock
from mcp.server.fastmcp import FastMCP
from . import ledger
from .core import BUG, L, PRICE, ROOT, T, digest, home, now, save, target_version

server = FastMCP(
    "ReleasePilot local operations",
    host="127.0.0.1",
    port=8766,
    stateless_http=True,
    json_response=True,
)
LABELS = {
    "com.docker.compose.project": T["project"],
    "com.docker.compose.service": T["service"],
    "com.docker.compose.project.working_dir": str(ROOT),
}


def docker(*args):
    p = subprocess.run(
        ["docker", "--host", "unix:///var/run/docker.sock", *args],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if p.returncode:
        raise RuntimeError("Native Docker operation failed")
    return p.stdout.strip()


def inspect():
    args = ["ps", "-aq", "--no-trunc"]
    for key, value in LABELS.items():
        args.extend(["--filter", f"label={key}={value}"])
    cid = docker(*args)
    if not re.fullmatch("[0-9a-f]{64}", cid):
        raise ValueError("Expected one existing local backend container")
    info = json.loads(docker("inspect", cid))[0]
    if info["Id"] != cid or any(
        info["Config"]["Labels"].get(k) != v for k, v in LABELS.items()
    ):
        raise ValueError("Target labels changed")
    state = info["State"]
    op = home() / "demo-stop.json"
    marker = json.loads(op.read_text()) if op.exists() else {}
    stopped_by_demo = (
        marker.get("id") == cid
        and marker.get("finished") == state["FinishedAt"]
        and state["Status"] == "exited"
    )
    return {
        "id": cid,
        "project": T["project"],
        "service": T["service"],
        "state": state["Status"],
        "oom": bool(state["OOMKilled"]),
        "exit_code": state["ExitCode"],
        "finished": state["FinishedAt"],
        "operator_stop": stopped_by_demo,
    }


@server.tool()
def inspect_target_service() -> dict:
    return inspect()


@server.tool()
def get_target_logs(lines: int = 20) -> dict:
    if not 1 <= lines <= L["log_lines"]:
        raise ValueError("Invalid log limit")
    logs = docker("logs", "--tail", str(lines), inspect()["id"])
    events = []
    for line in logs.splitlines()[-lines:]:
        try:
            obj = json.loads(line)
            if (
                isinstance(obj, dict)
                and obj.get("event") == "quote_created"
                and re.fullmatch("[a-f0-9]{32}", str(obj.get("id", "")))
            ):
                events.append({"event": "quote_created", "id": obj["id"]})
        except ValueError:
            continue
    return {"requested_lines": lines, "events": events}


@server.tool()
def read_display_source() -> dict:
    if PRICE.resolve() != PRICE or PRICE.stat().st_size > 4096:
        raise ValueError("Source outside supported scope")
    src = PRICE.read_text()
    return {
        "path": "target-app/frontend/price.js",
        "sha256": digest(src),
        "target_release": target_version(),
        "constant_line": next(
            (
                i
                for i, line in enumerate(src.splitlines(), 1)
                if line.strip() == "return 100;"
            ),
            None,
        ),
        "seed_matches": src == BUG,
    }


def stop_demo():
    with FileLock(str(home() / "engine.lock"), timeout=5):
        before = inspect()
        if before["state"] != "running":
            raise ValueError("Backend must be running before an operator stop")
        docker("stop", "--time", "5", before["id"])
        after = inspect()
        if after["id"] != before["id"] or after["state"] != "exited":
            raise ValueError("Stop could not be confirmed")
        save(
            home() / "demo-stop.json",
            {"id": after["id"], "finished": after["finished"], "at": now()},
        )
        return inspect()


def start(run, inspect_fn=inspect, start_fn=None):
    with FileLock(str(home() / "engine.lock"), timeout=5):
        r = ledger.get(run)
        proposal = r["proposal"]
        if (
            proposal["action"] != "start_backend"
            or proposal["origin"] != "live"
            or proposal["run"] != run
            or proposal["project"] != T["project"]
            or proposal["service"] != T["service"]
        ):
            raise ValueError("Live start was not proposed")
        phase = ledger.claim(run, proposal)
        if phase == "done":
            return r["result"]
        current = inspect_fn()
        if current["id"] != proposal["target_id"]:
            result = "target_changed"
        elif current["state"] == "running":
            result = "already_running"
        elif (
            current["state"] != "exited" or current["finished"] != proposal["finished"]
        ):
            result = "precondition_changed"
        elif phase == "reconcile":
            result = "unconfirmed_previous_attempt"
        else:
            (start_fn or (lambda cid: docker("start", cid)))(current["id"])
            result = "started"
        return ledger.finish(run, result)


@server.tool()
def start_approved_target_service(run_id: str) -> dict:
    return {"result": start(run_id)}


if __name__ == "__main__":
    server.run(transport="streamable-http")
