"""Reviewed pins and limits. Changing a value changes the experiment, so it needs review."""

from __future__ import annotations

import hashlib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


class Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ModelPin(Frozen):
    repository: str
    file: str
    bytes: int = Field(gt=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    license: str


class RuntimePin(Frozen):
    project: str
    tag: str
    commit: str = Field(min_length=7)
    release_asset: str
    release_asset_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ServerConfig(Frozen):
    context: int = Field(ge=512, le=4096)
    threads: int = Field(ge=1, le=4)


class Limits(Frozen):
    startup_seconds: float = Field(gt=0)
    request_seconds: float = Field(gt=0)
    max_tokens: int = Field(gt=0, le=192)
    memory_start_mib: int
    memory_floor_mib: int
    peak_rss_mib: int
    swap_growth_mib: int


class Config(Frozen):
    schema_version: str = Field(alias="schema", pattern=r"^rp\.local\.runtime\.v1$")
    model: ModelPin
    runtime: RuntimePin
    server: ServerConfig
    limits: Limits


def load_config(path: Path) -> Config:
    return Config.model_validate_json(path.read_bytes())


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()
