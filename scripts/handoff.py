"""Exercise a reproducible source archive outside its checkout. Offline caches only."""

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from scripts.package_release import ROOT, TOP, build, check, skipped


def verify(condition, why):
    if not condition:
        raise ValueError(why)


def extract(directory):
    verify(not directory.resolve().is_relative_to(ROOT), "temporary directory inside checkout")
    problems = check()
    verify(not problems, problems)
    first, _ = build(directory)
    second = directory / "repeat"
    second.mkdir()
    verify(first.read_bytes() == build(second)[0].read_bytes(), "non-reproducible build")
    with zipfile.ZipFile(first) as z:
        verify(z.namelist() == (ROOT / "CONTENTS.txt").read_text().splitlines(), "source manifest")
        for member in z.infolist():
            relative = Path(member.filename).relative_to(TOP)
            mode = member.external_attr >> 16
            verify(stat.S_ISREG(mode) and stat.S_IMODE(mode) in (0o644, 0o755), "member mode")
            verify(not skipped(relative) and ".git" not in relative.parts, "private member")
            path = Path(z.extract(member, directory))
            path.chmod(stat.S_IMODE(mode))
            verify(path.read_bytes() == (ROOT / relative).read_bytes(), "member digest")
            if os.name == "posix":
                verify(stat.S_IMODE(path.stat().st_mode) == stat.S_IMODE(mode), "lost mode")
    return directory / TOP


# Executed in a fresh interpreter from the extracted source.
SMOKE = """
import asyncio,json,os,sys
from pathlib import Path
import releasepilot,fastapi,mcp
from targets.harness import target
from releasepilot.engine.service import Service
root=Path.cwd()
state=Path(os.environ["RP_STATE"])
if Path(sys.prefix)!=root/".venv" or Path(releasepilot.__file__).resolve().parent!=root/"releasepilot":
    raise RuntimeError("foreign project")
if not all(Path(m.__file__).resolve().is_relative_to(root/".venv") for m in (fastapi,mcp)):
    raise RuntimeError("foreign libraries")
if any(Path(x).resolve().is_relative_to(Path(sys.argv[1])) for x in sys.path):
    raise RuntimeError("checkout import path")
for fault,want in [("","pass"),("wrong_row","inconclusive")]:
    with target("inventory",state/want,fault=fault) as t:
        service=Service(state/want/"state",environ=t.environ)
        doc=asyncio.run(t.verify(service,"reserve-widgets"))
        run=service.store.directory/"engine-runs"/doc["run_id"]
        exported=json.loads((run/"report.json").read_bytes())
        if not (exported["verdict"]==doc["verdict"]==want and t.boundary.attempts==1
                and (run/"summary.md").stat().st_size and doc["correlation_id"] not in str(exported)):
            raise RuntimeError("handoff result or export")
        print(want,"exported")
"""


def exercise(directory, root):
    verify(sys.platform == "linux" and os.geteuid() != 0, "requires non-root Linux")
    tools = {}
    for name in ("uv", "node", "npm"):
        path = shutil.which(name)
        verify(path and not Path(path).resolve().is_relative_to(ROOT), "checkout tool")
        tools[name] = Path(path)
    base = Path(sys.base_prefix) / "bin/python3.11"
    verify(base.is_file() and not base.resolve().is_relative_to(ROOT), "external Python 3.11 required")
    env = {
        "HOME": str(Path.home()),
        "PATH": os.pathsep.join([str(tools["node"].parent), "/usr/bin", "/bin"]),
        "LANG": "C.UTF-8",
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "RP_STATE": str(directory / "state"),
        "RP_REQUIRE_BROWSER": "1",
        "TMPDIR": str(directory),
        "UV_OFFLINE": "1",
        "UV_PYTHON_DOWNLOADS": "never",
        "npm_config_offline": "true",
        "npm_config_userconfig": "/dev/null",
    }
    for key in ("UV_CACHE_DIR", "npm_config_cache", "PLAYWRIGHT_BROWSERS_PATH"):
        if key in os.environ:
            verify(not Path(os.environ[key]).resolve().is_relative_to(ROOT), "checkout cache")
            env[key] = os.environ[key]

    def call(*args):
        print("running", args[0], args[1], flush=True)
        result = subprocess.run(
            args, cwd=root, env=env, text=True, stdout=subprocess.PIPE, timeout=300, check=True
        )
        return result.stdout

    call(tools["uv"], "sync", "--locked", "--offline", "--no-install-project", "--python", base)
    call(tools["npm"], "ci", "--offline", "--ignore-scripts", "--no-audit", "--no-fund")
    call(tools["npm"], "ls", "--depth=0")
    call(tools["uv"], "pip", "check", "--python", root / ".venv/bin/python")
    for file in ("uv.lock", "package-lock.json"):
        verify((ROOT / file).read_bytes() == (root / file).read_bytes(), "lock drift")
    node = tools["node"]
    for dep in ("playwright", "@playwright/mcp"):
        path = call(node, "-p", f"require.resolve('{dep}')").strip()
        verify(Path(path).resolve().is_relative_to(root / "node_modules"), "nonlocal Node resolution")
    verify(os.access(root / "scripts/engine", os.X_OK), "launcher lost mode")
    py = root / ".venv/bin/python"
    cli = [py, "-m", "releasepilot.cli", "target"]
    verify("verify" in call(*cli, "--help"), "help")
    verify(
        json.loads(call(*cli, "schema")) == json.loads((root / "docs/target-schemas.json").read_bytes()),
        "schema",
    )
    external = directory / "external"
    shutil.copytree(root / "targets/inventory", external)
    verify("reserve-widgets" in call(*cli, "validate", external / "profile.json"), "external profile")
    print(call(py, "-c", SMOKE, ROOT))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--structure-only", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        root = extract(directory)
        print("two identical ZIPs, manifest and extraction checked")
        if not args.structure_only:
            exercise(directory, root)


if __name__ == "__main__":
    main()
