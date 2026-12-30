"""Owned-server lifecycle, preflight and smoke, against a fake server. No model is involved."""

from __future__ import annotations

import json
import os
import struct
import time
from pathlib import Path

import pytest

from releasepilot.local import preflight as pf
from releasepilot.local import smoke as sm
from releasepilot.local.config import load_config, sha256_file
from releasepilot.local.resources import Sampler, memory
from releasepilot.local.runtime import LocalError, Server, inspect_runtime
from scripts import local_protocol_gguf, local_smoke
from tests.local_support import CONFIG, config, fake_binary, fake_model, processes_under, records

pytestmark = pytest.mark.skipif(not Path("/proc/net/tcp").exists(), reason="needs Linux /proc")


@pytest.fixture(autouse=True)
def idle_host(monkeypatch):
    """Other tests may leave browsers running; these check behaviour, not this machine."""
    monkeypatch.setattr(sm, "competing_processes", lambda: [])


def server(tmp_path: Path, mode: str = "first", record: Path | None = None, **options) -> Server:
    runtime = inspect_runtime(fake_binary(tmp_path / "bin"), sha256_file)
    values = {"context": 1536, "threads": 2, "log": tmp_path / "server.log", "startup_seconds": 20}
    return Server(runtime, fake_model(tmp_path / "model.gguf", mode, record), **{**values, **options})


def generate(s: Server, seconds: float = 10):
    grammar = r'root ::= "{\"sample\":\"" ("a1" | "b2") "\"}"'
    return s.complete("sys", "user", grammar, max_tokens=192, deadline=time.monotonic() + seconds)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_reviewed_config_is_bounded():
    c = load_config(CONFIG)
    assert c.limits.request_seconds == 12 and c.limits.max_tokens == 192
    assert c.server.threads == 2 and 1024 <= c.server.context <= 2048


def test_inspect_and_required_flags(tmp_path):
    runtime = inspect_runtime(fake_binary(tmp_path / "ok"), sha256_file)
    assert runtime.commit == "8b8de44c2" and not runtime.missing
    old = inspect_runtime(fake_binary(tmp_path / "old", "--drop=--cache-ram"), sha256_file)
    assert old.missing == ("--cache-ram",)
    with pytest.raises(LocalError, match="runtime_missing_flags"):
        Server(old, tmp_path / "m", context=1536, threads=2, log=tmp_path / "l", startup_seconds=1)
    with pytest.raises(LocalError, match="runtime_not_executable"):
        inspect_runtime(tmp_path / "absent", sha256_file)
    broken = tmp_path / "broken"
    broken.write_text("#!/bin/sh\nexit 127\n")
    broken.chmod(0o755)
    with pytest.raises(LocalError, match="runtime_unusable"):
        inspect_runtime(broken, sha256_file)


def test_lifecycle_scrubbed_environment_and_no_proxy(tmp_path, monkeypatch):
    for name in ("LLAMA_ARG_CTX_SIZE", "HF_TOKEN", "GROQ_API_KEY", "http_proxy", "HTTP_PROXY"):
        monkeypatch.setenv(name, "http://192.0.2.1:9")
    seen = tmp_path / "seen.jsonl"
    s = server(tmp_path, record=seen)
    with s:
        pid = s.pid
        done = generate(s)
        assert json.loads(done.content) == {"sample": "a1"}
        assert done.output_tokens == 12 and done.server_ms == 3
        with pytest.raises(LocalError, match="already_started"):
            s.start()
    assert not alive(pid)
    env = set(records(seen, "env")[0])
    assert "LLAMA_API_KEY" in env
    assert not env & {"LLAMA_ARG_CTX_SIZE", "HF_TOKEN", "GROQ_API_KEY", "http_proxy", "HTTP_PROXY"}
    argv = records(seen, "argv")[0]
    assert argv[argv.index("--cache-ram") + 1] == "0"
    assert argv[argv.index("--host") + 1] == "127.0.0.1"
    assert argv[argv.index("--parallel") + 1] == "1"
    sent = records(seen, "completion")[0]
    assert (sent["temperature"], sent["top_k"], sent["cache_prompt"], sent["n_predict"]) == (0, 1, False, 192)
    assert s.stop() == {"exit_code": None, "port_closed": True}
    with pytest.raises(LocalError, match="not_started"):
        _ = s.pid


@pytest.mark.parametrize(
    "mode, code",
    [
        ("no_auth", "identity_mismatch"),
        ("wrong_model", "identity_mismatch"),
        ("startup_exit", "startup_failed"),
        ("startup_hang", "startup_timeout"),
    ],
)
def test_startup_failures_leave_no_child(tmp_path, mode, code):
    s = server(tmp_path, mode, startup_seconds=3)
    with pytest.raises(LocalError, match=code):
        s.start()
    assert s.process is None and not processes_under(tmp_path)


@pytest.mark.parametrize(
    "mode, expected", [("http500", "http_500"), ("die", "transport"), ("overflow", "context_overflow")]
)
def test_request_failures_are_typed(tmp_path, mode, expected):
    with server(tmp_path, mode) as s, pytest.raises(LocalError, match=expected):
        generate(s)


def test_deadline_covers_all_three_requests(tmp_path):
    with server(tmp_path, "slow") as s:
        began = time.monotonic()
        with pytest.raises(TimeoutError):
            generate(s, seconds=0.5)
        assert time.monotonic() - began < 3
        with pytest.raises(TimeoutError):
            generate(s, seconds=-1)


def test_memory_readings_and_low_latch():
    assert memory()["total"] > 0
    with Sampler(floor_mib=10**9, interval=0.01) as sampler:
        sampler.pid = os.getpid()
        time.sleep(0.05)
    assert sampler.low.is_set() and sampler.usage.peak_rss_mib > 0


def test_preflight_finds_runtime_and_verified_weights(tmp_path, monkeypatch):
    home = tmp_path / "home"
    binary = fake_binary(home / "rp-runtime/bin")
    model = fake_model(home / "models" / load_config(CONFIG).model.file)
    (model.parent / "ggml-vocab-x.gguf").write_bytes(b"vocab")
    (home / "models/link").symlink_to(home)
    monkeypatch.setattr(pf, "competing_processes", lambda: [])
    cfg = config(model)
    report = pf.preflight(cfg, home)
    assert report["ready"], report["checks"]
    assert report["runtimes"][0]["path"] == str(binary)
    kinds = {Path(m["path"]).name: (m["kind"], m["pinned"]) for m in report["models"]}
    assert kinds["ggml-vocab-x.gguf"] == ("vocabulary_only", False)
    assert kinds[cfg.model.file] == ("weights_candidate", True)
    explicit = pf.preflight(cfg, home, runtime=binary, model=model)
    assert explicit["ready"]


def test_preflight_is_not_ready_without_weights_or_on_a_busy_host(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "rp-runtime/bin").mkdir(parents=True)
    bad = home / "rp-runtime/bin/llama-server"
    bad.write_text("#!/bin/sh\nexit 1\n")
    bad.chmod(0o755)
    monkeypatch.setattr(pf, "competing_processes", lambda: [(1, "chrome")])
    monkeypatch.setattr(pf.shutil, "which", lambda _: None)
    report = pf.preflight(load_config(CONFIG), home)
    assert not report["ready"] and report["runtimes"][0]["usable"] is False
    assert report["checks"]["model"] is False and report["checks"]["idle"] is False


def test_smoke_with_a_double_is_labelled_plumbing(tmp_path):
    binary = fake_binary(tmp_path / "bin")
    model = fake_model(tmp_path / "model.gguf")
    report = sm.smoke(
        load_config(CONFIG).model_copy(update={"limits": config().limits}), binary, model, tmp_path / "out"
    )
    assert report["passed"] and report["evidence"] == "plumbing_only"
    assert [r["label"] for r in report["requests"]] == ["first", "warm"]
    assert json.loads((tmp_path / "out/smoke.json").read_text())["shutdown"]["port_closed"]
    with pytest.raises(FileExistsError):
        sm.smoke(config(), binary, model, tmp_path / "out")


@pytest.mark.parametrize("mode, outcome", [("slow", "timeout"), ("http500", "http_500")])
def test_smoke_failure_is_reported_not_passed(tmp_path, mode, outcome):
    report = sm.smoke(
        config(request_seconds=0.5),
        fake_binary(tmp_path / "bin"),
        fake_model(tmp_path / "model.gguf", mode),
        tmp_path / "out",
    )
    assert not report["passed"] and report["requests"][0]["outcome"] == outcome
    assert report["shutdown"]["port_closed"] and len(report["requests"]) == 1


def test_smoke_refuses_a_busy_or_starved_host(tmp_path, monkeypatch, capsys):
    assert "competing_processes" in sm.host_refusal(config(), lambda: [(7, "chrome")])
    assert "low_memory" in sm.host_refusal(config(memory_start_mib=10**9), lambda: [])
    monkeypatch.setattr(local_smoke, "smoke", lambda *a: (_ for _ in ()).throw(LocalError("host_not_ready")))
    argv = ["--runtime", "r", "--model", "m", "--out", str(tmp_path / "o")]
    assert local_smoke.main(argv) == 2 and "host_not_ready" in capsys.readouterr().err


def synthetic_vocab(path: Path) -> None:
    def text(value: str) -> bytes:
        return struct.pack("<Q", len(value)) + value.encode()

    tokens = text("tokenizer.ggml.tokens") + struct.pack("<IIQ", 9, 8, 3) + b"".join(map(text, "abc"))
    other = text("general.name") + struct.pack("<I", 8) + text("x")
    path.write_bytes(b"GGUF" + struct.pack("<IQQ", 3, 0, 2) + other + tokens)


def test_protocol_gguf_is_deterministic_and_keeps_the_tokenizer(tmp_path):
    vocab = tmp_path / "vocab.gguf"
    synthetic_vocab(vocab)
    records_, size = local_protocol_gguf.tokenizer(vocab)
    assert size == 3 and len(records_) == 1
    local_protocol_gguf.write(vocab, tmp_path / "a.gguf")
    local_protocol_gguf.write(vocab, tmp_path / "b.gguf")
    assert (tmp_path / "a.gguf").read_bytes() == (tmp_path / "b.gguf").read_bytes()
    assert local_protocol_gguf.tokenizer(tmp_path / "a.gguf") == (records_, 3)
    with pytest.raises(FileExistsError):
        local_protocol_gguf.write(vocab, tmp_path / "a.gguf")
    (tmp_path / "bad").write_bytes(b"nope")
    with pytest.raises(ValueError):
        local_protocol_gguf.tokenizer(tmp_path / "bad")


@pytest.mark.skipif(
    not (os.environ.get("RP_LLAMA_SERVER") and os.environ.get("RP_PROTOCOL_GGUF")),
    reason="set RP_LLAMA_SERVER and RP_PROTOCOL_GGUF to exercise a real llama-server",
)
def test_real_llama_server_protocol(tmp_path):
    runtime = inspect_runtime(Path(os.environ["RP_LLAMA_SERVER"]), sha256_file)
    model = Path(os.environ["RP_PROTOCOL_GGUF"])
    log = tmp_path / "server.log"
    with Server(runtime, model, context=1536, threads=2, log=log, startup_seconds=60) as s:
        assert json.loads(generate(s, seconds=60).content)["sample"] in ("a1", "b2")
