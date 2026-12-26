from pathlib import Path

from scripts import handoff, package_release


def test_extract_source(tmp_path):
    root = handoff.extract(tmp_path)
    assert (root / "scripts/engine").is_file()
    for rel in (
        "private/sample.json",
        "private-fixtures/key",
        "state/reviews/file.diff",
        "test/.git",
        "thing.key",
        "private.jsonl",
        ".npmrc",
        "credentials.json",
    ):
        assert package_release.skipped(Path(rel))
        assert not (root / rel).exists()
