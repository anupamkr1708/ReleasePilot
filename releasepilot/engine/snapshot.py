"""Parser for the Playwright MCP accessibility snapshot. All content is untrusted data."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .errors import EngineError

MAX_SNAPSHOT_CHARS = 60_000
NODE = re.compile(
    r'^(?P<role>[a-z]+)(?: (?P<name>"(?:[^"\\]|\\.)*"))?(?P<attrs>(?: \[[^\]\n]*\])*)'
    r"(?::(?: (?P<value>.*))?)?$"
)
REF = re.compile(r"\[ref=(e\d{1,6})\]")


@dataclass(frozen=True)
class Node:
    role: str
    name: str | None
    ref: str | None
    value: str | None
    disabled: bool


@dataclass(frozen=True)
class Page:
    url: str
    nodes: tuple[Node, ...]


def _scalar(raw: str) -> str:
    if raw.startswith('"') and raw.endswith('"'):
        try:
            return str(json.loads(raw))
        except ValueError:
            return raw[1:-1]
    return raw


def parse(text: str) -> Page:
    if len(text) > MAX_SNAPSHOT_CHARS:
        raise EngineError("snapshot_too_large", "page exceeds the bounded observation")
    urls = re.findall(r"^- Page URL: (.+)$", text, re.M)
    blocks = re.findall(r"^### Snapshot\n```yaml\n(.*?)\n```$", text, re.M | re.S)
    if len(urls) != 1 or len(blocks) != 1 or "### Open tabs" in text:
        raise EngineError("snapshot_format", "expected one page and one snapshot")
    nodes = []
    for line in blocks[0].splitlines():
        body = line.strip()
        if not body.startswith("- "):
            continue
        body = body[2:]
        if body.startswith("'"):  # YAML single-quoted key: '' is a literal quote
            match = re.match(r"^'((?:[^']|'')*)'(.*)$", body)
            if not match:
                continue
            body = match[1].replace("''", "'") + match[2]
        node = NODE.fullmatch(body)
        if not node:
            continue
        ref = REF.search(node["attrs"])
        nodes.append(
            Node(
                role=node["role"],
                name=_scalar(node["name"]) if node["name"] else None,
                ref=ref[1] if ref else None,
                value=_scalar(node["value"]) if node["value"] else None,
                disabled="[disabled]" in node["attrs"],
            )
        )
    return Page(urls[0], tuple(nodes))
