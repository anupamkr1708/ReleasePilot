#!/usr/bin/env python3
"""Build and verify the distributable source ZIP. Local only: it writes one ZIP and one CONTENTS.txt.

    .venv/bin/python scripts/package_release.py --out DIR     # write DIR/releasepilot-<version>-final.zip (never overwrites)
    .venv/bin/python scripts/package_release.py --check       # build into a temp dir, extract, compare, scan; exit 0 if clean

The archive holds exactly one top-level `releasepilot/` directory. Excluded: virtualenvs, node_modules, `.rp` runtime
state, `.git`, caches, databases, logs, `.env` files (only `.env.example` ships), measurement output and anything that
looks like a credential. Entries are sorted, timestamps are fixed and executable bits are preserved so the same tree
always yields the same ZIP. Nested archives, links and special files are refused.
"""

import argparse
import hashlib
import os
import re
import stat
import sys
import tempfile
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOP = "releasepilot"
FIXED_TIME = (2026, 12, 14, 0, 0, 0)
SKIP_DIRS = {
    "private",
    ".private",
    "private-fixtures",
    "engine-runs",
    "reviews",
    ".cache",
    ".venv",
    "node_modules",
    ".rp",
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".playwright-mcp",
    "rp-backups",
    "htmlcov",
    "dist",
    "build",
    ".idea",
    ".vscode",
}
SKIP_SUFFIXES = (".pyc", ".pyo", ".log", ".db", ".sqlite", ".sqlite3", ".swp", ".zip", ".tar", ".gz")
SKIP_NAMES = {
    "private.jsonl",
    "rows.jsonl",
    ".npmrc",
    ".pypirc",
    ".netrc",
    "credentials.json",
    ".env",
    ".DS_Store",
    "Thumbs.db",
    "desktop.ini",
    "operator-heldout.json",
}
SECRET = re.compile(
    rb"(AIza[0-9A-Za-z_\-]{30,}|gsk_[A-Za-z0-9]{30,}|ghp_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)


def skipped(rel: Path) -> bool:
    parts = rel.parts
    if any(p in SKIP_DIRS or p.endswith(".egg-info") for p in parts[:-1]):
        return True
    name = parts[-1]
    if name == ".git" or name.endswith((".pem", ".key", ".pfx", ".diff", ".patch")):
        return True
    if (
        name in SKIP_NAMES
        or name == ".coverage"
        or name.startswith(".coverage.")
        or (name.startswith(".env.") and name != ".env.example")
        or name.endswith(SKIP_SUFFIXES)
        or ".sqlite-" in name
    ):
        return True
    return parts[:2] == ("docs", "measured") and name != "README.md"


def files(root: Path = ROOT):
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.endswith(".egg-info"))
        for f in sorted(filenames):
            p = Path(dirpath, f)
            rel = p.relative_to(root)
            if skipped(rel):
                continue
            st = p.lstat()
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                raise SystemExit(f"FAIL: {rel} is a link or special file; refusing to package it")
            if f != ".git":  # linked worktrees use a regular file instead of a directory
                out.append(rel)
    return sorted(out, key=lambda r: r.as_posix())


def contents_text(rels):
    names = sorted({f"{TOP}/{r.as_posix()}" for r in rels} | {f"{TOP}/CONTENTS.txt"})
    return "\n".join(names) + "\n"


def version(root: Path = ROOT):
    return tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]


def scan(rels, root: Path = ROOT):
    bad = []
    for r in rels:
        if SECRET.search((root / r).read_bytes()):
            bad.append(r.as_posix())
    return bad


def build(out_dir: Path, root: Path = ROOT):
    rels = files(root)
    hits = scan(rels, root)
    if hits:
        raise SystemExit(f"FAIL: possible credential in {hits}; refusing to package")
    dest = Path(out_dir) / f"{TOP}-{'.'.join(version(root).split('.')[:2])}-final.zip"
    if dest.exists():
        raise SystemExit(f"FAIL: {dest} exists; packages are never overwritten")
    text = contents_text(rels)
    with zipfile.ZipFile(dest, "x", zipfile.ZIP_DEFLATED) as z:
        for r in sorted(set(rels) | {Path("CONTENTS.txt")}, key=lambda p: p.as_posix()):
            data = text.encode() if r.as_posix() == "CONTENTS.txt" else (root / r).read_bytes()
            mode = 0o755 if r.as_posix() != "CONTENTS.txt" and (root / r).stat().st_mode & 0o111 else 0o644
            info = zipfile.ZipInfo(f"{TOP}/{r.as_posix()}", FIXED_TIME)
            info.compress_type, info.external_attr = zipfile.ZIP_DEFLATED, (stat.S_IFREG | mode) << 16
            z.writestr(info, data)
    return dest, text


def check(root: Path = ROOT):
    problems = []
    with tempfile.TemporaryDirectory() as tmp:
        dest, text = build(Path(tmp), root)
        with zipfile.ZipFile(dest) as z:
            names = [i.filename for i in z.infolist()]
            if len(names) != len(set(names)):
                problems.append("duplicate members")
            for i in z.infolist():
                n = i.filename
                if n.startswith("/") or ".." in n.split("/") or not n.startswith(TOP + "/"):
                    problems.append(f"bad member path {n}")
                if (i.external_attr >> 16) & 0o170000 == stat.S_IFLNK:
                    problems.append(f"symlink {n}")
                if n.endswith((".zip", ".tar", ".gz")):
                    problems.append(f"nested archive {n}")
            z.extractall(tmp)
            ex = Path(tmp, TOP)
            listed = (ex / "CONTENTS.txt").read_text()
            if listed != text:
                problems.append("CONTENTS.txt differs from the archive listing")
            for r in files(root):
                a, b = root / r, ex / r
                if (
                    not b.is_file()
                    or hashlib.sha256(a.read_bytes()).digest() != hashlib.sha256(b.read_bytes()).digest()
                ):
                    problems.append(f"digest differs or missing: {r}")
            modes = {i.filename: (i.external_attr >> 16) & 0o111 for i in zipfile.ZipFile(dest).infolist()}
            for r in files(
                root
            ):  # extractall does not restore modes, so compare the archive's recorded modes
                if bool(modes.get(f"{TOP}/{r.as_posix()}")) != bool((root / r).stat().st_mode & 0o111):
                    problems.append(f"executable bit differs: {r}")
            for forbidden in (".env", ".rp", ".git", "node_modules", ".venv"):
                if (ex / forbidden).exists():
                    problems.append(f"forbidden entry {forbidden}")
        committed = (root / "CONTENTS.txt").read_text() if (root / "CONTENTS.txt").exists() else None
        if committed is not None and committed != text:
            problems.append("the committed CONTENTS.txt is stale; run package_release.py --write-contents")
    return problems


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--out")
    g.add_argument("--check", action="store_true")
    g.add_argument("--write-contents", action="store_true", help="refresh CONTENTS.txt in the tree")
    a = p.parse_args(argv)
    if a.write_contents:
        (ROOT / "CONTENTS.txt").write_text(contents_text(files()))
        print("CONTENTS.txt refreshed")
        return 0
    if a.check:
        problems = check()
        for x in problems:
            print("FAIL:", x, file=sys.stderr)
        print(
            "ok archive complete, clean to extract, digests and modes match"
            if not problems
            else f"{len(problems)} problem(s)"
        )
        return 1 if problems else 0
    dest, _ = build(Path(a.out))
    print(dest)
    return 0


if __name__ == "__main__":
    sys.exit(main())
