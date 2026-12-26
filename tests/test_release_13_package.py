"""1.3: archive completeness, clean extraction, version consistency, script hygiene."""
import importlib.util
import os
import re
import stat
import subprocess
import tomllib
import zipfile
from pathlib import Path

import pytest

from releasepilot.core import ROOT


def load():
    spec = importlib.util.spec_from_file_location("package_release", ROOT / "scripts/package_release.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_version_is_consistent_across_pyproject_lock_and_changelog():
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    lock = (ROOT / "uv.lock").read_text()
    assert re.search(r'name = "releasepilot"\nversion = "%s"\nsource = \{ editable' % re.escape(version), lock)
    first = re.search(r"^## \[([0-9.]+)\]", (ROOT / "CHANGELOG.md").read_text(), re.M)[1]
    assert first == version == "1.3.0"


def test_the_archive_is_complete_clean_to_extract_and_matches_the_tree():
    assert load().check() == []


def test_contents_txt_lists_exactly_the_distributable_files():
    pk = load()
    assert (ROOT / "CONTENTS.txt").read_text() == pk.contents_text(pk.files())


@pytest.mark.parametrize("linked", [True, False])
def test_git_metadata_stays_out_of_the_archive_and_manifest(tmp_path, linked):
    pk = load()
    tree = tmp_path / "source"
    (tree / ".github").mkdir(parents=True)
    (tree / ".github/workflow.yml").write_text("name: test")
    (tree / ".gitattributes").write_text("* text=auto")
    (tree / "pyproject.toml").write_text('[project]\nversion="1.3.0"\n')
    if linked:
        (tree / ".git").write_text("gitdir: /synthetic/worktrees/example\n")
    else:
        (tree / ".git").mkdir()
        (tree / ".git/HEAD").write_text("ref: refs/heads/example\n")
    expected = sorted("releasepilot/" + name for name in (
        ".gitattributes", ".github/workflow.yml", "CONTENTS.txt", "pyproject.toml",
    ))
    archive, manifest = pk.build(tmp_path, tree)
    assert manifest.splitlines() == expected
    with zipfile.ZipFile(archive) as z:
        assert z.namelist() == expected
        assert z.read("releasepilot/CONTENTS.txt") == manifest.encode()
    assert pk.check(tree) == []


def test_nothing_private_would_ship(tmp_path):
    pk = load()
    shipped = {r.as_posix() for r in pk.files()}
    assert ".env.example" in shipped
    for bad in (".env", ".rp/x", "node_modules/x", ".venv/x", "rp-backups/x", "a.sqlite", "a.sqlite-wal", "x.log", "docs/measured/run.json", ".coverage", ".coverage.host.1", "eval/operator-heldout.json"):
        assert pk.skipped(Path(bad)), bad
    assert not pk.skipped(Path("docs/measured/README.md"))
    assert not any(re.search(r"(^|/)(\.env|.*\.sqlite.*|.*\.zip)$", s) and s != ".env.example" for s in shipped)


def test_packaging_refuses_credentials_links_and_overwrites(tmp_path):
    pk = load()
    tree = tmp_path / "t"
    (tree / "scripts").mkdir(parents=True)
    (tree / "pyproject.toml").write_text('[project]\nname="x"\nversion="1.3.0"\n')
    (tree / "ok.txt").write_text("hello")
    dest, _ = pk.build(tmp_path, tree)
    assert dest.name == "releasepilot-1.3-final.zip"
    with pytest.raises(SystemExit, match="never overwritten"):
        pk.build(tmp_path, tree)
    (tree / "leak.txt").write_text("key = AIza" + "A" * 35)
    with pytest.raises(SystemExit, match="credential"):
        pk.build(tmp_path / "other", tree) if (tmp_path / "other").mkdir() is None else None
    (tree / "leak.txt").unlink()
    (tree / "link").symlink_to(tree / "ok.txt")
    with pytest.raises(SystemExit, match="link or special"):
        pk.files(tree)


def test_a_stale_contents_file_is_reported(tmp_path):
    pk = load()
    tree = tmp_path / "t"; tree.mkdir()
    (tree / "pyproject.toml").write_text('[project]\nname="x"\nversion="1.3.0"\n')
    (tree / "a.txt").write_text("a")
    (tree / "CONTENTS.txt").write_text("releasepilot/a.txt\n")
    assert any("stale" in p for p in pk.check(tree))


def test_every_shell_script_parses_is_executable_and_has_lf_endings():
    for f in sorted(p for p in (ROOT / "scripts").iterdir() if p.is_file()):
        text = f.read_text(errors="replace")
        if f.suffix == ".sh" or f.name in ("qa", "engine"):
            assert subprocess.run(["bash", "-n", str(f)]).returncode == 0, f
            assert f.stat().st_mode & stat.S_IXUSR, f"{f.name} must keep its executable bit"
        assert "\r\n" not in text, f"{f.name} has CRLF line endings"


def test_the_example_env_has_no_values_and_ci_stays_offline_and_unprivileged():
    for line in (ROOT / ".env.example").read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            key, _, val = line.partition("=")
            assert val in ("", "false"), f"{key} must not carry a value"
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    assert "permissions:\n  contents: read" in ci and "secrets." not in ci and "pull_request_target" not in ci
    assert "package_release.py --check" in ci and "uv sync --locked" in ci and "npm ci --ignore-scripts" in ci
