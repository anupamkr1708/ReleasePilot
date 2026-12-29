"""One isolated interpreter, one bounded controlled exchange, no provider or project imports."""

import hashlib
import json
import os
import re
import sys
import time

SYSTEM_SHA = "b4f6c0bf96837584cb705afff143992cee6a63ce78d3a670adafd699e5b86f97"


def restrict() -> None:
    if sys.platform == "linux":
        import resource

        for item, cap in (
            (resource.RLIMIT_CPU, 2),
            (resource.RLIMIT_AS, 128 * 1024**2),
            (resource.RLIMIT_FSIZE, 0),
        ):
            _, hard = resource.getrlimit(item)
            value = cap if hard < 0 else min(cap, hard)
            resource.setrlimit(item, (value, value))

    def guard(event: str, args: tuple[object, ...]) -> None:
        if event.startswith(("socket.", "subprocess.", "ctypes.", "os.")) or event == "open":
            raise PermissionError

    sys.addaudithook(guard)


def main() -> None:
    if not sys.flags.isolated or not sys.flags.no_site or len(sys.argv) != 2:
        raise ValueError
    restrict()
    raw = sys.stdin.buffer.read(6145)
    sys.stdout.write(respond(raw, sys.argv[1]))


def respond(raw: bytes, mode: str) -> str:
    if len(raw) > 6144:
        raise ValueError
    req = json.loads(raw)
    if (
        set(req) != {"schema", "instructions", "model", "temperature", "limit", "message"}
        or req["schema"] != "rp.ipc.1"
        or req["model"] != "openai/gpt-oss-120b"
        or req["temperature"] != 0
        or req["limit"] != 192
        or hashlib.sha256(req["instructions"].encode()).hexdigest() != SYSTEM_SHA
    ):
        raise ValueError
    msg = req["message"]
    choices = msg["alternatives"]
    if (
        set(msg) != {"objective", "alternatives", "schema_correction"}
        or not 2 <= len(choices) <= 8
        or any(set(x) != {"id", "attributes", "operation"} for x in choices)
    ):
        raise ValueError
    if (
        type(msg["schema_correction"]) is not bool
        or not isinstance(msg["objective"], str)
        or len(msg["objective"]) > 220
        or len({x["id"] for x in choices}) != len(choices)
        or any(
            not re.fullmatch(r"c[0-9a-f]{16}", x["id"])
            or not isinstance(x["operation"], str)
            or not isinstance(x["attributes"], dict)
            for x in choices
        )
    ):
        raise ValueError
    if mode == "crash":
        raise ValueError
    if mode == "slow":
        time.sleep(15)
    if mode == "large":
        return "x" * 5000
    if mode == "canary":
        if "RP_TEST_CANARY" in os.environ or os.getcwd() == sys.path[0]:
            raise ValueError
        try:
            sys.audit("socket.connect", None)
        except PermissionError:
            pass
        else:
            raise ValueError
    # A position-only protocol double. It never reads the objective or infers meaning.
    decision = mode if mode in {"clarify", "abstain"} else "propose"
    ranking = [choices[0]["id"]] if decision == "propose" else []
    if mode == "stale":
        ranking = ["c0000000000000000"]
    content = json.dumps(dict(decision=decision, ranking=ranking))
    if mode == "missing" or (mode == "repair" and not msg["schema_correction"]):
        content = "{"
    status = mode if mode in {"outage", "quota"} else "reply"
    usage = (
        None
        if mode == "missing"
        else dict(input_tokens=11, output_tokens=5, reasoning_tokens=0, total_tokens=16)
    )
    return json.dumps(dict(status=status, content=content if status == "reply" else "", usage=usage))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(2)
