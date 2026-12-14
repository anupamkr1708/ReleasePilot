import json
import re
import shlex
from releasepilot.accessibility import parse
from releasepilot.browser import REQUIRED
from releasepilot.cli import parser
from releasepilot.core import ROOT, T
from releasepilot.evaluation import CASES
from releasepilot.replay import DATA


def test_captured_real_snapshot():
    c, selected, o = parse(
        (ROOT / "fixtures/captured-member.mcp.txt").read_text(), T["origin"] + "/"
    )
    assert {entry["role"] for entry in c.values()} == {"combobox", "button"}
    assert selected == o.customer == "member" and o.displayed == 100 and o.http == 200


def test_docs_cli_commands_parse():
    commands = set()
    for name in ("README.md", "docs/SETUP.md", "docs/DEMO.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        for block in re.findall(chr(96) * 3 + r"bash\n(.*?)" + chr(96) * 3, text, re.S):
            for line in block.splitlines():
                match = re.search(
                    r"(?:bash scripts/qa |(?:^|\.venv/bin/)releasepilot )(.+)", line
                )
                if match:
                    args = shlex.split(match[1].removesuffix(")"))
                    commands.add(parser().parse_args(args).cmd)
    assert {
        "run",
        "approve",
        "reject",
        "show",
        "resume",
        "publish",
        "replay",
        "eval",
        "reset-display",
        "verify",
        "eval-show",
    } <= commands


def test_schema_and_manifest_consistency():
    d = json.loads((ROOT / "docs/playwright-tool-schemas.json").read_text())
    assert all(s <= set(d[k]["properties"]) for k, s in REQUIRED.items())
    g = json.loads((ROOT / "docs/github-tool-schemas.json").read_text())
    assert {"query", "perPage"} <= set(g["search_issues"]["properties"])
    assert {"method", "owner", "repo", "title", "body"} <= set(
        g["issue_write"]["properties"]
    )
    assert len({c["id"] for c in CASES}) == len(CASES)
    assert all(c["fixture"] in DATA for c in CASES)


def test_documented_acceptance_stages_exist_in_the_script():
    script = (ROOT / "scripts/wsl_acceptance.sh").read_text()
    stages = set(re.findall(r"^(\w[\w-]*)\)$", script, re.M))
    mentioned = set()
    for name in ("README.md", "docs/SETUP.md", "docs/DEMO.md", "docs/UPGRADE.md", "docs/EXPERIMENT.md"):
        mentioned |= set(re.findall(r"wsl_acceptance\.sh (\w[\w-]*)", (ROOT / name).read_text(encoding="utf-8")))
    assert mentioned and mentioned <= stages, mentioned - stages


def test_every_documented_eval_suite_and_flag_is_real():
    p = parser()
    for argv in (
        ["eval", "--suite", "experiment", "--mode", "both", "--repeats", "2", "--plan"],
        ["eval", "--suite", "experiment-offline", "--mode", "both"],
        ["eval", "--suite", "experiment", "--mode", "both", "--repeats", "2", "--manifest", "eval/operator-heldout.json"],
        ["eval", "--suite", "experiment", "--state", "corrected", "--allow-unfrozen"],
        ["eval-show", ".rp/eval-experiment-both.json"],
        ["verify", "RUN"],
        ["show", "RUN", "--summary"],
        ["freeze"],
    ):
        p.parse_args(argv)


def test_new_scenarios_and_fixtures_are_wired_consistently():
    from releasepilot.core import CONTRACT

    assert CONTRACT["version"] == "quotes.v2"
    assert {j.get("intent", "final") for j in CONTRACT["journeys"].values()} == {"final", "preview"}
    manifest = json.loads((ROOT / "eval/experiment.json").read_text())
    for c in manifest["cases"]:
        assert c["scenario"] in CONTRACT["journeys"]
        for fixture in ((c["fixture"],) if isinstance(c["fixture"], str) else c["fixture"].values()):
            assert fixture in DATA
