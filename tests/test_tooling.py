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


# ---- 1.3 P1.2: memory instrumentation tells valid, partial, exited and unreadable samples apart ----
def fake_proc(root, tree):
    """tree: {pid: (ppid, rss_kib or None, pss_kib or None)}. Builds a miniature /proc."""
    for pid, (ppid, rss, pss) in tree.items():
        d = root / str(pid)
        d.mkdir(parents=True)
        (d / "stat").write_text(f"{pid} (x) S {ppid} 0 0\n")
        if rss is not None:
            (d / "status").write_text(f"Name:\tx\nVmRSS:\t{rss} kB\n")
        if pss is not None:
            (d / "smaps_rollup").write_text(f"Rss: {rss} kB\nPss:\t{pss} kB\n")


def test_a_complete_tree_is_flagged_complete_and_summed(tmp_path):
    m = load("measure")
    fake_proc(tmp_path, {10: (1, 1000, 800), 11: (10, 500, 300)})
    t = m.sample_tree(10, tmp_path)
    assert t["complete"] and t["processes"] == 2 and t["rss_bytes"] == 1500 * 1024 and t["pss_bytes"] == 1100 * 1024
    assert (t["exited"], t["permission_denied"], t["read_errors"]) == (0, 0, 0)


def test_a_process_that_exited_is_not_a_permission_problem_and_makes_the_sample_partial(tmp_path):
    m = load("measure")
    fake_proc(tmp_path, {10: (1, 1000, 800)})
    t = m.sample_tree(10, tmp_path)
    assert t["complete"]
    # the listed child vanishes before it is read: simulated by patching the reader for pid 11
    real = m.read_process
    m.read_process = lambda pid, proc="/proc": ("exited", None, None) if pid == 11 else real(pid, proc)
    fake_proc(tmp_path, {11: (10, 1, 1)})
    t = m.sample_tree(10, tmp_path)
    assert not t["complete"] and t["exited"] == 1 and t["permission_denied"] == 0 and t["processes"] == 1


def test_unreadable_processes_are_counted_as_permission_and_a_partial_sum_is_a_lower_bound(tmp_path, monkeypatch):
    m = load("measure")
    fake_proc(tmp_path, {10: (1, 1000, 800), 11: (10, 700, 600)})
    real = Path.read_text

    def deny(self, *a, **k):
        if self.parent.name == "11" and self.name != "stat":
            raise PermissionError(13, "denied")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", deny)
    t = m.sample_tree(10, tmp_path)
    assert t["permission_denied"] == 1 and t["exited"] == 0 and not t["complete"] and t["processes"] == 1
    assert t["pss_bytes"] == 800 * 1024, "only what was readable; the summary must call it a lower bound"
    assert m.read_process(11, tmp_path)[0] == "permission"
    assert m.read_process(99, tmp_path)[0] == "exited"


def test_nothing_readable_gives_null_not_zero(tmp_path):
    m = load("measure")
    t = m.sample_tree(4242, tmp_path)  # empty /proc: the root itself is gone
    assert t["processes"] == 0 and t["rss_bytes"] is None and t["pss_bytes"] is None and not t["complete"]


def sample(tree, vm_used=1000, containers=(), t=0.0, drift=0.0, **extra):
    return {"t_s": t, "drift_s": drift, "vm": {"mem_used": vm_used, "swap_used": 0}, "containers": list(containers), "tree": tree,
            "errors": extra.pop("errors", []), **extra}


def tree(rss, pss, complete=True, **kw):
    return {"processes": 1, "listed": 1, "unreadable": 0, "exited": 0, "permission_denied": 0, "read_errors": 0,
            "pss_readable": 1, "rss_bytes": rss, "pss_bytes": pss, "complete": complete, **kw}


def test_summary_headline_uses_complete_samples_only_and_reports_valid_counts_and_errors():
    m = load("measure")
    mib = 1024**2
    samples = [
        sample(tree(100 * mib, 80 * mib), t=0.0),
        sample(tree(900 * mib, 700 * mib, complete=False, permission_denied=2), t=2.0, drift=0.1, errors=["docker_stats:no_containers_seen"]),
        sample(tree(None, None, complete=False, exited=1), t=6.0, drift=0.9),
        sample(tree(120 * mib, 90 * mib), t=7.0, drift=0.5, vm_used=None),
    ]
    s = m.summarize(samples, 6.0, 2.0)
    assert s["tree_pss_mib_peak"] == 90.0, "the partial 700 MiB sample is not a headline figure"
    assert s["tree_pss_mib_peak_partial_lower_bound"] == 700.0
    assert s["valid_samples"]["tree_complete"] == {"valid": 2, "of": 4} and s["valid_samples"]["tree_partial_or_better"]["valid"] == 3
    assert s["valid_samples"]["vm"] == {"valid": 3, "of": 4} and s["valid_samples"]["containers"]["valid"] == 0
    assert s["containers_mib_peak_sum_at_one_sample"] is None and s["windows_vmmem_mib_peak"] is None
    assert s["collection_errors"] == ["docker_stats:no_containers_seen"] and s["tree_unreadable_max"] == {"exited": 1, "permission_denied": 2}
    assert s["timing"]["max_drift_s"] == 0.9 and s["timing"]["late_samples"] == 1
    empty = m.summarize([sample(tree(None, None, complete=False))], 1.0, 2.0)
    assert empty["tree_pss_mib_peak"] is None and empty["tree_rss_mib_peak_upper_bound"] is None
    assert m.summarize([], 0.0, 2.0)["vm_used_mib_peak"] is None
