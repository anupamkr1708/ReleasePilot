"""Write a tiny random-weight Qwen2 GGUF from a llama.cpp vocabulary file, using only the stdlib.

It lets the real llama-server be exercised without any model download. Its output is noise, so it
proves launch, templating, grammar and shutdown behaviour and nothing about language ability.

    python -m scripts.local_protocol_gguf llama.cpp/models/ggml-vocab-qwen2.gguf protocol.gguf
"""

from __future__ import annotations

import array
import random
import struct
import sys
from pathlib import Path
from typing import BinaryIO

U32, F32, STRING, ARRAY = 4, 6, 8, 9
FIXED = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
WIDTH, HEADS, HIDDEN, ALIGN = 64, 4, 128, 32


def _read(handle: BinaryIO, size: int) -> bytes:
    data = handle.read(size)
    if len(data) != size:
        raise ValueError("truncated GGUF")
    return data


def _u32(handle: BinaryIO) -> int:
    return int(struct.unpack("<I", _read(handle, 4))[0])


def _u64(handle: BinaryIO) -> int:
    return int(struct.unpack("<Q", _read(handle, 8))[0])


def _text(value: str) -> bytes:
    data = value.encode()
    return struct.pack("<Q", len(data)) + data


def _skip(handle: BinaryIO, kind: int) -> None:
    if kind in FIXED:
        _read(handle, FIXED[kind])
    elif kind == STRING:
        _read(handle, _u64(handle))
    elif kind == ARRAY:
        item, count = _u32(handle), _u64(handle)
        for _ in range(count):
            _skip(handle, item)
    else:
        raise ValueError(f"unknown GGUF value type {kind}")


def tokenizer(path: Path) -> tuple[list[bytes], int]:
    """Raw tokenizer key/value records and the vocabulary size."""
    records, size = [], 0
    with path.open("rb") as handle:
        if _read(handle, 4) != b"GGUF" or _u32(handle) < 2:
            raise ValueError("not a GGUF v2+ file")
        _u64(handle)
        for _ in range(_u64(handle)):
            start = handle.tell()
            key = _read(handle, _u64(handle)).decode()
            kind = _u32(handle)
            if key == "tokenizer.ggml.tokens":
                _u32(handle)
                size = _u64(handle)
                handle.seek(-12, 1)
            _skip(handle, kind)
            end = handle.tell()
            if key.startswith("tokenizer."):
                handle.seek(start)
                records.append(_read(handle, end - start))
    if not size:
        raise ValueError("vocabulary has no tokens")
    return records, size


def write(vocab: Path, out: Path) -> None:
    records, size = tokenizer(vocab)
    numbers = {
        "context_length": 2048,
        "embedding_length": WIDTH,
        "block_count": 1,
        "feed_forward_length": HIDDEN,
        "attention.head_count": HEADS,
        "attention.head_count_kv": HEADS,
    }
    meta = [_text("general.architecture") + struct.pack("<I", STRING) + _text("qwen2")]
    meta += [_text(f"qwen2.{k}") + struct.pack("<II", U32, v) for k, v in numbers.items()]
    meta.append(_text("qwen2.attention.layer_norm_rms_epsilon") + struct.pack("<If", F32, 1e-6))

    source = random.Random(0)
    noise = array.array("f", (source.gauss(0, 0.02) for _ in range(4096))).tobytes()

    def fill(count: int, value: float | None = None) -> bytes:
        if value is not None:
            return array.array("f", [value]).tobytes() * count
        return (noise * (count * 4 // len(noise) + 1))[: count * 4]

    # (name, dimensions fastest first, data)
    tensors: list[tuple[str, tuple[int, ...], bytes]] = [
        ("token_embd.weight", (WIDTH, size), fill(WIDTH * size))
    ]
    for part in ("attn_q", "attn_k", "attn_v"):
        tensors.append((f"blk.0.{part}.weight", (WIDTH, WIDTH), fill(WIDTH * WIDTH)))
        tensors.append((f"blk.0.{part}.bias", (WIDTH,), fill(WIDTH, 0.0)))
    tensors.append(("blk.0.attn_output.weight", (WIDTH, WIDTH), fill(WIDTH * WIDTH)))
    for part, shape in (("gate", (WIDTH, HIDDEN)), ("up", (WIDTH, HIDDEN)), ("down", (HIDDEN, WIDTH))):
        tensors.append((f"blk.0.ffn_{part}.weight", shape, fill(WIDTH * HIDDEN)))
    for name in ("blk.0.attn_norm", "blk.0.ffn_norm", "output_norm"):
        tensors.append((f"{name}.weight", (WIDTH,), fill(WIDTH, 1.0)))

    head = b"GGUF" + struct.pack("<IQQ", 3, len(tensors), len(meta) + len(records))
    head += b"".join(meta) + b"".join(records)
    offset, blobs = 0, []
    for name, dims, data in tensors:
        head += _text(name) + struct.pack(f"<I{len(dims)}QIQ", len(dims), *dims, 0, offset)
        padded = data + b"\0" * (-len(data) % ALIGN)
        blobs.append(padded)
        offset += len(padded)
    with out.open("xb") as handle:
        handle.write(head + b"\0" * (-len(head) % ALIGN))
        handle.writelines(blobs)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    write(Path(sys.argv[1]), Path(sys.argv[2]))
