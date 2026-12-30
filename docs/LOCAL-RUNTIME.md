# Local runtime: feasibility with no provider spend

Checks whether a pinned llama.cpp build and a 0.5B model run on this host within its memory and time limits.
It measures the runtime. It says nothing about how well the model chooses; see the
[local selection pilot](LOCAL-SELECTION.md) for that.

Nothing here downloads, installs, contacts a provider or modifies another project. Pins and limits are in
`eval/local/runtime.json`. Run from the repository root in WSL after `uv sync --locked`.

## 1. Preflight (read only)

```sh
.venv/bin/python -m scripts.local_preflight
```

It runs version and help checks on `~/rp-runtime/bin/llama-server`, and the executable on `PATH`. It searches
`~/models` and the llama.cpp and Hugging Face caches; and hashes
files that could be the pinned weights. `ggml-vocab-*` files are tokenizers, not weights. Exit status 0 means
ready and 3 means not ready, with the failing check named under `checks`. Use `--runtime PATH` or
`--model PATH` to point at specific files. Close browsers inside WSL and any other inference process first.

## 2. Optional: exercise your binary before downloading anything

This writes a random-weight model from a vocabulary file that llama.cpp ships. Output is noise.

```sh
.venv/bin/python -m scripts.local_protocol_gguf \
  ~/models/ggml-vocab-qwen2.gguf /tmp/protocol.gguf
.venv/bin/python -m scripts.local_smoke \
  --runtime ~/rp-runtime/bin/llama-server \
  --model /tmp/protocol.gguf --out "$HOME/rp-smoke-plumbing"
```

The vocabulary path depends on where the source tree is; preflight lists the `ggml-vocab-*` files it sees.
Expect `"evidence": "plumbing_only"` and `"passed": true`.

## 3. Only if something is missing

Each download below is optional and needs your decision.

**Runtime**, only if your build is unusable. About 24 MB to download and 60 MB unpacked.

```sh
mkdir -p ~/rp-runtime && cd ~/rp-runtime
curl -fLO https://github.com/ggml-org/llama.cpp/releases/download/b13000/llama-b13000-bin-ubuntu-x64.tar.gz
echo 'a36d4c8c7e7cd80f6bef6d99289a6141d5adc6810c3854eaf3e0fe193179ed7a  llama-b13000-bin-ubuntu-x64.tar.gz' \
  | sha256sum -c && tar xzf llama-b13000-bin-ubuntu-x64.tar.gz
```

**Weights**, only if preflight found none. 491,400,032 bytes, Apache-2.0.

```sh
mkdir -p ~/models && cd ~/models
curl -fL -o qwen2.5-0.5b-instruct-q4_k_m.gguf \
  https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF/resolve/main/qwen2.5-0.5b-instruct-q4_k_m.gguf
echo '74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db  qwen2.5-0.5b-instruct-q4_k_m.gguf' \
  | sha256sum -c
```

If the hash does not match, do not use the file.

## 4. Smoke test with the real model

```sh
.venv/bin/python -m scripts.local_smoke --runtime PATH/llama-server --model PATH/weights.gguf \
  --out "$HOME/rp-smoke-1"
```

One server, loopback only, two threads, one slot, 1,536 tokens of context, CPU only, prompt cache off.
Two neutral requests, at most 192 output tokens each. `smoke.json` records cold load time, both request
times, token counts, peak resident memory, minimum available memory, swap growth and whether the port closed.

| Check | Accept when |
|---|---|
| `completed` | Both requests return grammar-conforming JSON |
| `latency` | The warm request takes at most 12 s |
| `memory` | Available memory stays at or above 400 MiB and the server peaks at or below 1,536 MiB |
| `swap` | System swap use grows by at most 64 MiB |
| `shutdown` | The server has exited and its port is closed |

Exit status is 0 when all pass, 3 when one fails and 2 when the run was refused. These thresholds were set
before any run on the target host. If the 12 s limit cannot be met, record that result. A different limit is a
different experiment with its own configuration.

## Limitations

* Swap growth is measured system wide, so other programs can move it.
* The grammar ends replies early, so a full 192-token generation is not timed.
* If the Python process is killed with `SIGKILL`, the server can survive. The next run refuses to start and
  prints its process ID; stop it yourself.
* Socket ownership is verified through `/proc`, so this is Linux and WSL only.
* The server's environment is rebuilt from a short list that omits `LD_LIBRARY_PATH`. A build that needs it
  shows as `runtime_unusable`; the official archive and a standard CMake build find their libraries without it.
