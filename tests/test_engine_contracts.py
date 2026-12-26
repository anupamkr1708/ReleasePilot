"""Profiles and contracts fail closed: nothing ambiguous or unverifiable loads."""

import ast
import json
import re
import shutil

import pytest

from releasepilot.core import ROOT
from releasepilot.engine.errors import ConfigError
from releasepilot.engine.spec import json_schemas, load


@pytest.mark.parametrize("name", ["inventory", "billing", "quote-desk"])
def test_every_bundled_profile_loads(name):
    target = load(ROOT / "targets" / name / "profile.json")
    assert len(target.scenarios) == 2 and len(target.sha256) == 64


@pytest.fixture
def copy(tmp_path):
    shutil.copytree(ROOT / "targets/inventory", tmp_path / "t", ignore=shutil.ignore_patterns("__pycache__"))
    return tmp_path / "t"


def edit(path, change):
    doc = json.loads(path.read_text())
    change(doc)
    path.write_text(json.dumps(doc))


def refused(copy, code, profile=None, scenario=None):
    if profile:
        edit(copy / "profile.json", profile)
    if scenario:
        edit(copy / "scenarios/reserve-widgets.json", scenario)
    with pytest.raises(ConfigError) as caught:
        load(copy / "profile.json")
    assert caught.value.code == code, caught.value
    return caught.value


def keep(prefixes):
    return lambda d: d.update(assertions=[a for a in d["assertions"] if a["evidence"].startswith(prefixes)])


@pytest.mark.parametrize(
    "code,change",
    [
        ("invalid_profile", lambda d: d.update(surprise=1)),
        ("invalid_profile", lambda d: d.pop("connection")),
        ("invalid_profile", lambda d: d.update(policy={"require_approval_for_every_write": False})),
        (
            "invalid_profile",
            lambda d: d["evidence_sources"].append({"adapter": "sql", "id": "x", "query": "DROP"}),
        ),
        ("invalid_profile", lambda d: d["evidence_sources"][1].update(table='x"; DROP TABLE y;--')),
        ("invalid_profile", lambda d: d["remediations"][0].update(operation="shell")),
        ("unsupported_schema_version", lambda d: d.update(schema_version="1")),
        ("artifact_missing", lambda d: d["remediations"][0].update(artifact="reviewed/none.json")),
        ("path_outside_root", lambda d: d["remediations"][0].update(artifact="../escape.json")),
        ("path_outside_root", lambda d: d["remediations"][0].update(target_file="/etc/passwd")),
        ("path_outside_root", lambda d: d["scenario_contracts"][0].update(file="../x.json")),
        ("unknown_assertion", lambda d: d["remediations"][0].update(applies_when_failed=["nope"])),
        ("production_write_refused", lambda d: d["target"].update(environment="production")),
        ("invalid_path", lambda d: d["evidence_sources"][0].update(path="//evil.test/x")),
        ("unknown_placeholder", lambda d: d["evidence_sources"][2].update(path="/api/stock/{input.other}")),
    ],
)
def test_bad_profiles_are_refused(copy, code, change):
    refused(copy, code, profile=change)


@pytest.mark.parametrize(
    "code,change",
    [
        ("no_independent_evidence", keep(("ui", "response:"))),
        ("uncorrelated_write", keep(("ui", "response:", "stock"))),
        ("unobserved_write", keep(("reservation", "ui"))),
        ("no_correlation", lambda d: d.update(correlation={})),
        ("unknown_evidence", lambda d: d["assertions"][0].update(evidence="guess")),
        ("unknown_ui_field", lambda d: d["assertions"][6].update(pointer="/other")),
        ("duplicate_assertion", lambda d: d["assertions"].append(d["assertions"][0])),
        ("invalid_scenario", lambda d: d["steps"][2].update(target={"role": "button"})),
        ("invalid_scenario", lambda d: d["steps"][2]["target"].update(css="#go")),
        ("invalid_scenario", lambda d: d["assertions"][0].update(op="contains")),
        ("invalid_scenario", lambda d: d["assertions"][0].pop("expected")),
        ("invalid_scenario", lambda d: d["inputs"].update(sku="../../x")),
        (
            "remote_schema_ref",
            lambda d: d["assertions"][2].update(
                op="matches_schema", expected={"$ref": "http://169.254.169.254/s.json"}
            ),
        ),
        (
            "invalid_schema",
            lambda d: d["assertions"][2].update(op="matches_schema", expected={"type": "nope"}),
        ),
    ],
)
def test_bad_scenarios_are_refused(copy, code, change):
    refused(copy, code, scenario=change)


def test_duplicate_keys_are_an_error(copy):
    path = copy / "profile.json"
    path.write_text(
        path.read_text().replace('"id": "inventory-local",', '"id": "a", "id": "inventory-local",')
    )
    refused(copy, "duplicate_key")


def test_a_symlinked_contract_is_refused(copy, tmp_path):
    real = copy / "scenarios/reserve-widgets.json"
    moved = tmp_path / "outside.json"
    real.rename(moved)
    real.symlink_to(moved)
    refused(copy, "symlink_refused")


def test_validation_errors_name_the_field(copy):
    error = refused(
        copy,
        "invalid_profile",
        profile=lambda d: (
            d["budgets"].update(journey_seconds=0)
            if "budgets" in d
            else d.update(budgets={"journey_seconds": 0})
        ),
    )
    assert "budgets.journey_seconds" in error.message


def test_the_digest_covers_the_contracts(copy):
    before = load(copy / "profile.json").sha256
    edit(copy / "scenarios/reserve-widgets.json", lambda d: d.update(objective="changed"))
    assert load(copy / "profile.json").sha256 != before


def test_the_published_json_schemas_are_current():
    published = json.loads((ROOT / "docs/target-schemas.json").read_text())
    assert published == json_schemas()


def test_the_engine_package_names_no_bundled_application():
    """A guard for the separation, not a proof of generality."""
    terms = (
        "quote desk",
        "/api/quotes",
        "quote_id",
        "inr",
        "inventory",
        "reservation",
        "billing",
        "subscription",
        "widget",
        "wid-001",
        "member",
        "4900",
    )
    for path in (ROOT / "releasepilot/engine").glob("*.py"):
        text = path.read_text().lower()
        found = [t for t in terms if re.search(rf"(?<![a-z]){re.escape(t)}(?![a-z])", text)]
        allowed = ["quote desk"] if path.name == "__init__.py" else []  # names the separate path
        assert [t for t in found if t not in allowed] == [], path.name


def test_the_engine_does_not_import_the_quote_desk_modules():
    allowed = {"files", "outcomes"}  # neutral helpers one level up
    for path in (ROOT / "releasepilot/engine").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom) and node.level == 2:
                names = [node.module] if node.module else [a.name for a in node.names]
                assert set(names) <= allowed, (path.name, names)


def test_both_browser_launchers_inherit_the_same_environment():
    from releasepilot import browser as legacy
    from releasepilot.engine.browser import ENV_ALLOWED

    source = ast.parse((ROOT / "releasepilot/browser.py").read_text())
    function = next(
        n for n in source.body if isinstance(n, ast.FunctionDef) and n.name == legacy.browser_config.__name__
    )
    tuples = [
        tuple(e.value for e in n.elts)
        for n in ast.walk(function)
        if isinstance(n, ast.Tuple) and all(isinstance(e, ast.Constant) for e in n.elts) and len(n.elts) > 4
    ]
    assert tuples == [ENV_ALLOWED]
