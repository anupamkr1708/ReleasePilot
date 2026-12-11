"""Evaluation freeze: hashes of everything that decides an experiment's outcome.

`releasepilot freeze` records them in eval/experiment.freeze.json. An experiment run
recomputes them and records whether they still match. A mismatch is reported, and a
live run refuses to proceed without --allow-unfrozen, so a result can never silently
come from a parser, baseline, prompt, model setting or assertion edited after the
cases were inspected.
"""
import hashlib
import inspect
import json
from importlib import metadata
from . import contract, core
from .core import CFG, L, ROOT, now, save
from .model import SDK_MAX_RETRIES
from .prompt import prompt_sha256

FREEZE = ROOT / "eval/experiment.freeze.json"


def _file(path):
    return hashlib.sha256((ROOT / path).read_bytes().replace(b"\r\n", b"\n")).hexdigest()


PROVIDER_PACKAGES = (
    "langchain-google-genai",
    "google-genai",
    "langchain-groq",
    "groq",
    "langchain-core",
    "langchain-mcp-adapters",
    "mcp",
    "pydantic",
)


def _tree(path):
    """Hash of every file under a directory (names and bytes, line endings normalised)."""
    h = hashlib.sha256()
    for p in sorted(q for q in (ROOT / path).rglob("*") if q.is_file() and "__pycache__" not in q.parts):
        h.update(p.relative_to(ROOT / path).as_posix().encode() + b"\0" + p.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return h.hexdigest()


def _version(name):
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return None


def components():
    assertions = "".join(
        inspect.getsource(f)
        for f in (core.assess, core._preview, core._inconclusive, core.classify)
    ) + (ROOT / "config/scenarios.json").read_text().replace("\r\n", "\n")
    models = json.dumps(
        {"models": CFG["models"], "sdk_max_retries": SDK_MAX_RETRIES}, sort_keys=True
    )
    providers = json.dumps({n: _version(n) for n in PROVIDER_PACKAGES}, sort_keys=True)
    return {
        "parser": _file("releasepilot/accessibility.py"),
        "baseline_rules": _file("releasepilot/baseline.py"),
        "planner_prompt": prompt_sha256(),
        # 1.2: everything else that decides what an evaluated run did.
        "action_contract": hashlib.sha256(
            (contract.CONTRACT_VERSION + contract.schema_sha256() + _file("releasepilot/contract.py")).encode()
        ).hexdigest(),
        "browser_loop": _file("releasepilot/browser.py"),
        "model_adapter": _file("releasepilot/model.py"),
        "evaluator": _file("releasepilot/evaluation.py"),
        "frontend": _tree("target-app/frontend"),
        "provider_versions": hashlib.sha256(providers.encode()).hexdigest(),
        "manifest": _file("eval/experiment.json"),
        "assertions": hashlib.sha256(assertions.encode()).hexdigest(),
        "model_configuration": hashlib.sha256(models.encode()).hexdigest(),
        # poll_seconds is a wait interval between snapshots, not an outcome-deciding limit.
        "limits": hashlib.sha256(
            json.dumps({k: v for k, v in L.items() if k != "poll_seconds"}, sort_keys=True).encode()
        ).hexdigest(),
    }


def record():
    doc = {
        "recorded_at": now(),
        "components": components(),
        "authorship": "Developer-authored. Every variant in eval/experiment.json was visible during implementation.",
    }
    save(FREEZE, doc)
    return doc


def check():
    current = components()
    if not FREEZE.exists():
        return {"status": "missing", "components": current, "mismatched": []}
    frozen = json.loads(FREEZE.read_text())["components"]
    bad = sorted(k for k in current if frozen.get(k) != current[k])
    return {
        "status": "frozen" if not bad else "modified",
        "components": current,
        "mismatched": bad,
        "recorded_at": json.loads(FREEZE.read_text())["recorded_at"],
    }
