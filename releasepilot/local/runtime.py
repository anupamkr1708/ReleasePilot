"""One owned llama.cpp server on 127.0.0.1: identity, launch, bounded requests, shutdown.

The child gets a scrubbed environment because llama.cpp reads LLAMA_ARG_* and HF_TOKEN. A random API
key and a socket-owner check make sure replies come from the process this object started.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import secrets
import socket
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

HOST = "127.0.0.1"
MAX_RESPONSE = 1 << 20
# Without these the run could use far more memory than declared or reach outside the host.
REQUIRED_FLAGS = (
    "--host",
    "--port",
    "--ctx-size",
    "--threads",
    "--threads-batch",
    "--parallel",
    "--n-gpu-layers",
    "--device",
    "--cache-ram",
    "--offline",
)
# Applied when the build supports them; the applied set is recorded with every run.
OPTIONAL_FLAGS: dict[str, tuple[str, ...]] = {
    "--fit": ("off",),
    "--ctx-checkpoints": ("0",),
    "--no-cache-idle-slots": (),
    "--no-webui": (),
    "--no-slots": (),
    "--log-verbosity": ("2",),
}


class LocalError(Exception):
    """A typed local failure. The code is safe to persist; messages carry no prompt text."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def clean_env(**extra: str) -> dict[str, str]:
    keep = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")
    return {**{k: os.environ[k] for k in keep if k in os.environ}, **extra}


@dataclass(frozen=True)
class Runtime:
    path: Path
    sha256: str
    version: str
    commit: str
    flags: frozenset[str]

    @property
    def missing(self) -> tuple[str, ...]:
        return tuple(f for f in REQUIRED_FLAGS if f not in self.flags)


def inspect_runtime(binary: Path, digest: Callable[[Path], str]) -> Runtime:
    """Run `--version` and `--help` only. Nothing is loaded."""
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise LocalError("runtime_not_executable", str(binary))
    outputs = []
    for flag in ("--version", "--help"):
        try:
            done = subprocess.run(
                [str(binary), flag], capture_output=True, text=True, timeout=30, env=clean_env(), check=False
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise LocalError("runtime_unusable", type(exc).__name__) from None
        if done.returncode != 0:
            raise LocalError("runtime_unusable", f"{flag} exited {done.returncode}")
        outputs.append(done.stdout + done.stderr)
    found = re.search(r"commit\s+([0-9a-f]{7,40})", outputs[0]) or re.search(
        r"\(([0-9a-f]{7,40})\)", outputs[0]
    )
    version = next((line for line in outputs[0].splitlines() if "version" in line.lower()), "")
    return Runtime(
        path=binary.resolve(),
        sha256=digest(binary),
        version=version.strip()[:200],
        commit=found[1] if found else "",
        flags=frozenset(re.findall(r"(?<![\w-])--[a-z0-9][a-z0-9-]*", outputs[1])),
    )


def owns_port(pid: int, port: int) -> bool | None:
    """Whether `pid` holds the listening socket on 127.0.0.1:port. None where /proc cannot tell."""
    try:
        rows = Path("/proc/net/tcp").read_text().splitlines()[1:]
        held = {os.readlink(fd) for fd in Path(f"/proc/{pid}/fd").iterdir()}
    except OSError:
        return None
    wanted = f"0100007F:{port:04X}"
    return any(
        f[1] == wanted and f[3] == "0A" and f"socket:[{f[9]}]" in held for f in (row.split() for row in rows)
    )


def listening(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(1)
        return probe.connect_ex((HOST, port)) == 0


@dataclass(frozen=True)
class Completion:
    content: str
    stop: str
    truncated: bool
    prompt_tokens: int
    output_tokens: int
    server_ms: float


class Server:
    """Context manager around one child process. A new start gets a new port and key."""

    def __init__(
        self,
        runtime: Runtime,
        model: Path,
        *,
        context: int,
        threads: int,
        log: Path,
        startup_seconds: float,
    ):
        if runtime.missing:
            raise LocalError("runtime_missing_flags", " ".join(runtime.missing))
        self.runtime, self.model = runtime, model.resolve()
        self.context, self.threads = context, threads
        self.log, self.startup = log, startup_seconds
        self.process: subprocess.Popen[bytes] | None = None
        self.port = 0
        self._key = ""
        self._log: IO[bytes] | None = None

    def command(self) -> list[str]:
        args = [str(self.runtime.path), "--model", str(self.model), "--host", HOST, "--port", str(self.port)]
        args += ["--ctx-size", str(self.context), "--parallel", "1"]
        args += ["--threads", str(self.threads), "--threads-batch", str(self.threads)]
        args += ["--n-gpu-layers", "0", "--device", "none", "--cache-ram", "0", "--offline"]
        for flag, values in OPTIONAL_FLAGS.items():
            if flag in self.runtime.flags:
                args += [flag, *values]
        return args

    @property
    def pid(self) -> int:
        if self.process is None:
            raise LocalError("not_started")
        return self.process.pid

    def start(self) -> float:
        """Launch, wait for health and verify identity. Returns cold load milliseconds."""
        if self.process is not None:
            raise LocalError("already_started")
        with socket.socket() as probe:
            probe.bind((HOST, 0))
            self.port = probe.getsockname()[1]
        self._key = secrets.token_hex(24)
        self._log = self.log.open("ab")
        began = time.monotonic()
        try:
            self.process = subprocess.Popen(
                self.command(),
                stdin=subprocess.DEVNULL,
                stdout=self._log,
                stderr=self._log,
                env=clean_env(LLAMA_API_KEY=self._key),
            )
            self._wait_ready(began + self.startup)
            loaded = (time.monotonic() - began) * 1000
            self._verify_identity()
        except BaseException:
            self.stop()
            raise
        return loaded

    def _wait_ready(self, deadline: float) -> None:
        assert self.process
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise LocalError("startup_failed", f"exit {self.process.returncode}; see {self.log.name}")
            try:
                self.request("/health", timeout=1)
                return
            except (TimeoutError, LocalError):
                time.sleep(0.1)
        raise LocalError("startup_timeout", f"not ready in {self.startup:g} s")

    def _verify_identity(self) -> None:
        if owns_port(self.pid, self.port) is False:
            raise LocalError("identity_mismatch", "another process owns the port")
        try:
            self.request("/props", timeout=5, authorized=False)
        except LocalError as exc:
            if exc.code != "http_401":
                raise
        else:
            raise LocalError("identity_mismatch", "server ignores the API key")
        props = self.request("/props", timeout=5)
        context = props.get("default_generation_settings", {}).get("n_ctx")
        if (
            Path(str(props.get("model_path", ""))).resolve() != self.model
            or props.get("total_slots") != 1
            or context != self.context
        ):
            raise LocalError("identity_mismatch", "model, slot count or context differs")

    def request(
        self, path: str, body: dict[str, Any] | None = None, *, timeout: float, authorized: bool = True
    ) -> dict[str, Any]:
        """Direct loopback HTTP. http.client never consults proxy variables."""
        connection = http.client.HTTPConnection(HOST, self.port, timeout=timeout)
        headers = {"Content-Type": "application/json"}
        if authorized:
            headers["Authorization"] = f"Bearer {self._key}"
        try:
            connection.request(
                "GET" if body is None else "POST",
                path,
                body=None if body is None else json.dumps(body).encode(),
                headers=headers,
            )
            response = connection.getresponse()
            payload = response.read(MAX_RESPONSE + 1)
        except TimeoutError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            raise LocalError("transport", type(exc).__name__) from None
        finally:
            connection.close()
        if response.status != 200:
            raise LocalError(f"http_{response.status}", path)
        if len(payload) > MAX_RESPONSE:
            raise LocalError("bad_response", "oversize")
        try:
            decoded = json.loads(payload)
        except ValueError:
            raise LocalError("bad_response", "not JSON") from None
        if not isinstance(decoded, dict):
            raise LocalError("bad_response", "not an object")
        return decoded

    def complete(
        self,
        system: str,
        user: str,
        grammar: str,
        *,
        max_tokens: int,
        deadline: float,
        seed: int = 0,
        before_send: Callable[[int], None] | None = None,
    ) -> Completion:
        """Apply the model's chat template once, check the fit, then generate greedily.

        `deadline` is a time.monotonic value shared by all three requests. `before_send` runs
        after the fit check and immediately before inference, so callers can record intent.
        """

        def left() -> float:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            return remaining

        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        prompt = self.request("/apply-template", {"messages": messages}, timeout=left()).get("prompt")
        if not isinstance(prompt, str):
            raise LocalError("bad_response", "no prompt")
        tokens = self.request(
            "/tokenize", {"content": prompt, "add_special": True, "parse_special": True}, timeout=left()
        ).get("tokens")
        if not isinstance(tokens, list) or not tokens:
            raise LocalError("bad_response", "no tokens")
        if len(tokens) + max_tokens > self.context:
            raise LocalError("context_overflow", f"{len(tokens)} prompt tokens")
        if before_send:
            before_send(len(tokens))
        raw = self.request(
            "/completion",
            {
                "prompt": tokens,
                "n_predict": max_tokens,
                "temperature": 0,
                "top_k": 1,
                "seed": seed,
                "cache_prompt": False,
                "stream": False,
                "grammar": grammar,
            },
            timeout=left(),
        )
        timings = raw.get("timings") or {}
        content, output = raw.get("content"), raw.get("tokens_predicted")
        if not isinstance(content, str) or type(output) is not int:
            raise LocalError("bad_response", "completion fields")
        return Completion(
            content=content,
            stop=str(raw.get("stop_type", "")),
            truncated=bool(raw.get("truncated")),
            prompt_tokens=len(tokens),
            output_tokens=output,
            server_ms=float(timings.get("prompt_ms", 0)) + float(timings.get("predicted_ms", 0)),
        )

    def stop(self) -> dict[str, Any]:
        """Terminate, then kill. Reports whether the process and its port are really gone."""
        code, closed = None, True
        if self.process is not None:
            self.process.terminate()
            try:
                code = self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                code = self.process.wait(timeout=10)
            closed = not listening(self.port)
            self.process = None
        if self._log:
            self._log.close()
            self._log = None
        return {"exit_code": code, "port_closed": closed}

    def __enter__(self) -> Server:
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()
