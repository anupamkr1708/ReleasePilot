"""A stdlib stand-in for llama-server with scripted failures. A test double, never model evidence.

The --model file is JSON: {"mode": "...", "record": "optional path", "rows_only": false}.
With rows_only, a failure mode leaves the warm-up request alone.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

FLAGS = (
    "--host --port --model --ctx-size --threads --threads-batch --parallel --n-gpu-layers --device "
    "--cache-ram --offline --fit --ctx-checkpoints --no-cache-idle-slots --no-webui --no-slots "
    "--log-verbosity"
)


def argument(name: str) -> str:
    return sys.argv[sys.argv.index(name) + 1]


def main() -> None:
    drop = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--drop=")), "")
    if "--version" in sys.argv:
        print("version: fake (build 13000, commit 8b8de44c2)", file=sys.stderr)
        return
    if "--help" in sys.argv:
        print("\n".join(f for f in FLAGS.split() if f != drop))
        return

    model = Path(argument("--model"))
    spec = json.loads(model.read_text())
    mode, record = spec.get("mode", "first"), spec.get("record")
    context = int(argument("--ctx-size"))
    key = os.environ.get("LLAMA_API_KEY", "")
    if mode == "startup_exit":
        sys.exit(3)
    if mode == "startup_hang":
        time.sleep(60)

    def note(kind: str, value: Any) -> None:
        if record:
            with open(record, "a") as handle:
                handle.write(json.dumps({"kind": kind, "value": value}) + "\n")

    note("env", sorted(os.environ))
    note("argv", sys.argv[1:])
    state: dict[str, Any] = {"messages": [], "rows": 0}

    def active() -> str:
        user = state["messages"][-1]["content"] if state["messages"] else ""
        return "first" if spec.get("rows_only") and "alternatives" not in user else mode

    def answer(grammar: str) -> str:
        user = state["messages"][-1]["content"]
        try:
            ids = [row["id"] for row in json.loads(user)["alternatives"]]
        except (ValueError, KeyError, TypeError):
            literals = re.findall(r'\(?"(a1|b2)\\?"', grammar)
            return json.dumps({"sample": literals[0] if literals else "a1"}, separators=(",", ":"))
        state["rows"] += 1
        if mode == "malformed" or (mode == "malformed_once" and state["rows"] == 1):
            return '{"decision":'
        decision, ranking = "propose", [ids[0]]
        if mode == "last":
            ranking = [ids[-1]]
        if mode == "unknown":
            ranking = ["k000000zz"]
        if mode in ("clarify", "abstain"):
            decision, ranking = mode, []
        return json.dumps({"decision": decision, "ranking": ranking}, separators=(",", ":"))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_: object) -> None:
            pass

        def send(self, status: int, body: dict[str, Any]) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def allowed(self) -> bool:
            return mode == "no_auth" or self.headers.get("Authorization") == f"Bearer {key}"

        def do_GET(self) -> None:
            if self.path == "/health":
                self.send(200, {"status": "ok"})
            elif not self.allowed():
                self.send(401, {})
            else:
                path = "/elsewhere.gguf" if mode == "wrong_model" else str(model.resolve())
                props = {"model_path": path, "total_slots": 1}
                self.send(200, {**props, "default_generation_settings": {"n_ctx": context}})

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if not self.allowed():
                self.send(401, {})
            elif self.path == "/apply-template":
                state["messages"] = body["messages"]
                note("messages", body["messages"])
                self.send(200, {"prompt": json.dumps(body["messages"])})
            elif self.path == "/tokenize":
                size = context if mode == "overflow" else max(1, len(body["content"]) // 4)
                self.send(200, {"tokens": list(range(size))})
            else:
                note("completion", {k: v for k, v in body.items() if k != "prompt"})
                if active() == "http500":
                    self.send(500, {})
                    return
                if active() == "die":
                    os._exit(9)
                if active() == "slow":
                    time.sleep(10)
                self.send(
                    200,
                    {
                        "content": answer(body["grammar"]),
                        "stop_type": "limit" if active() == "truncated" else "eos",
                        "truncated": active() == "truncated",
                        "tokens_predicted": 12,
                        "timings": {"prompt_ms": 1.0, "predicted_ms": 2.0},
                    },
                )

    ThreadingHTTPServer(("127.0.0.1", int(argument("--port"))), Handler).serve_forever()


if __name__ == "__main__":
    main()
