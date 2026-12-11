import importlib.util
import json
import subprocess
import sys
from pathlib import Path
import pytest
from releasepilot.core import ROOT
from .test_idempotency import legacy_db


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_size_parsing_matches_docker_stats_output():
    m = load("measure")
    assert m.parse_bytes("12.5MiB") == int(12.5 * 1024**2) and m.parse_bytes("192MiB") == 192 * 1024**2
    assert m.parse_bytes("1.5GiB") == int(1.5 * 1024**3) and m.parse_bytes("900KiB") == 900 * 1024
    with pytest.raises(ValueError):
        m.parse_bytes("lots")


def test_sampler_reads_this_hosts_memory_and_process_tree():
    m = load("measure")
    info = m.read_meminfo()
    assert 0 < info["mem_used"] <= info["mem_total"]
    import os

    tree = m.sample_tree(os.getpid())
    assert tree["processes"] >= 1 and tree["rss_bytes"] > 0 and tree["pss_bytes"] <= tree["rss_bytes"] * 2


def test_measure_run_records_separate_labelled_series(tmp_path):
    out = tmp_path / "m.json"
    r = subprocess.run(
        [sys.executable, str(ROOT / "scripts/measure.py"), "--no-docker", "--interval", "0.3", "--out", str(out),
         "--", sys.executable, "-c", "import time; x=bytearray(30_000_000); time.sleep(1.0)"],
        capture_output=True, text=True, timeout=60,
    )
    assert r.returncode == 0, r.stderr
    doc = json.loads(out.read_text())
    s = doc["summary"]
    assert doc["exit_code"] == 0 and doc["docker_sampled"] is False and s["samples"] >= 3
    assert s["peaks_are"].startswith("maximum of sampled") and "do_not_add" in s
    assert s["tree_pss_mib_peak"] >= 25 and s["containers_mib_peak_sum_at_one_sample"] is None
    assert s["interval_achieved_mean_s"] is not None and s["windows_vmmem_mib_peak"] is None  # unmeasured stays null


def test_migration_check_works_on_a_copy_and_leaves_the_original(tmp_path):
    db = tmp_path / "old.sqlite"
    legacy_db(db)
    before = db.read_bytes()
    r = subprocess.run([sys.executable, str(ROOT / "scripts/migration_check.py"), str(db)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr + r.stdout
    assert "OK: 2 existing rows preserved" in r.stdout and "rollback-safe" in r.stdout
    assert db.read_bytes() == before  # byte-identical: the check only touched a copy


def test_cli_rejects_a_variant_that_could_smuggle_url_parameters():
    from releasepilot.cli import parser

    p = parser()
    assert p.parse_args(["run", "standard", "--variant", "desk-plain"]).variant == "desk-plain"
    for bad in ("desk&rid=x", "../x", "A", "a b", "x" * 33):
        with pytest.raises(SystemExit):
            p.parse_args(["run", "standard", "--variant", bad])
