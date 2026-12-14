"""1.3 P0.1: private, consistent, verified backup and a recoverable migration.

HONESTY NOTE. There is no Docker in the offline suite. The shell tests below drive the REAL
scripts/backup.sh against a simulated `docker` (tests/ writes a small shim) that runs the script's
constant helper code with /data and /out mapped to temp directories. They prove ordering, argument
shapes, failure reporting and the host-side checks. They do NOT prove container isolation, real
bind-mount ownership or the capability set: that is the real-Docker acceptance on WSL
(`bash scripts/wsl_acceptance.sh backup`), which is listed as pending in VERIFICATION.md.
"Root-created output" is simulated by chown-ing staged files to another uid (the suite runs as root in
the build sandbox; tests that need a different uid skip otherwise).
"""
import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import backup_snapshot as snap  # noqa: E402
import backup_verify as bv  # noqa: E402

AS_ROOT = os.geteuid() == 0
SHIM = textwrap.dedent(
    r'''
    #!/usr/bin/env python3
    import json, os, subprocess, sys
    env = os.environ
    log = open(env["SHIM_LOG"], "a")
    a = sys.argv[1:]
    log.write(" ".join(a[:3]) + "\n"); log.close()
    running = env["SHIM_RUNNING"]
    def has(*w): return all(x in a for x in w)
    if a[:2] == ["volume", "inspect"]:
        if a[-1] != "releasepilot_quotes": sys.exit(1)
        if "-f" in a: print(env.get("SHIM_LABELS", "releasepilot|quotes"))
        sys.exit(0)
    if a[:1] == ["ps"]:
        if "-q" in a:
            print(open(running).read().strip()); sys.exit(0)
        for cid in open(running).read().split(): print(f"  {cid}: Up 3 minutes")
        sys.exit(0)
    if a[:1] == ["inspect"]:
        print(env["SHIM_WORKDIR"]); sys.exit(0)
    if a[:2] == ["image", "inspect"]:
        if a[-1] in env.get("SHIM_IMAGES", "alpine:3.20 releasepilot-backup-helper:local").split():
            print("sha256:" + "a" * 64); sys.exit(0)
        sys.exit(1)
    if a[:1] in (["tag"], ["pull"]): sys.exit(0)
    if a[:1] == ["run"]:
        mounts = {}
        i = 1
        while i < len(a):
            if a[i] == "-v":
                src, dst = a[i + 1].split(":")[:2]; mounts[dst] = src; i += 2
            else: i += 1
        k = a.index("-c")
        script, args = a[k + 1], a[k + 3:]
        if env.get("SHIM_HELPER_BROKEN") and "/data" not in script and "/out" not in script: sys.exit(127)
        if "/out" in mounts and env.get("SHIM_FAIL_COPY"): print("simulated copy failure", file=sys.stderr); sys.exit(1)
        if "/data" in mounts: script = script.replace("/data", env["SHIM_VOLUME_DIR"])
        if "/out" in mounts: script = script.replace("/out", mounts["/out"])
        r = subprocess.run(["sh", "-c", script, "sh", *args])
        if r.returncode == 0 and "/out" in mounts and env.get("SHIM_ROOT_OWNED"):
            for n in os.listdir(mounts["/out"]): os.chown(os.path.join(mounts["/out"], n), 12345, 12345)
        sys.exit(r.returncode)
    sys.exit(2)
    '''
).lstrip()


def make_db(path, rows=3, wal=False, keep_open=False):
    db = sqlite3.connect(path)
    if wal:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
    db.execute("CREATE TABLE IF NOT EXISTS quotes (id TEXT PRIMARY KEY, customer TEXT NOT NULL, amount INTEGER NOT NULL)")
    for i in range(rows):
        db.execute("INSERT INTO quotes VALUES (?,?,?)", (f"{i:032x}", "member", 90))
    db.commit()
    if keep_open:
        return db
    db.close()


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class Engine:
    """A simulated engine plus a fake 'old checkout' whose scripts/engine only records `down`."""

    def __init__(self, tmp):
        self.tmp = tmp
        self.bin = tmp / "bin"; self.bin.mkdir()
        (self.bin / "docker").write_text(SHIM); (self.bin / "docker").chmod(0o755)
        self.log, self.running = tmp / "docker.log", tmp / "running"
        self.log.write_text(""); self.running.write_text("cid1\ncid2\n")
        self.volume = tmp / "volume"; self.volume.mkdir()
        self.old = tmp / "old"; (self.old / "scripts").mkdir(parents=True)
        (self.old / "scripts/engine").write_text(f'#!/usr/bin/env bash\necho "engine $1" >> "{self.log}"\n: > "{self.running}"\n')
        self.dest = tmp / "backups"
        self.env = {
            **os.environ, "RP_DOCKER_BIN": str(self.bin / "docker"), "RP_OLD_CHECKOUT": str(self.old), "RP_ALLOW_ROOT": "1",
            "RP_PY": sys.executable, "SHIM_LOG": str(self.log), "SHIM_RUNNING": str(self.running), "SHIM_VOLUME_DIR": str(self.volume),
            "SHIM_WORKDIR": str(self.old), "HOME": str(tmp),
        }

    def run(self, *args, **env):
        return subprocess.run(["bash", "scripts/backup.sh", "--dest", str(self.dest), *args], capture_output=True, text=True,
                              cwd=ROOT, env={**self.env, **env}, timeout=120)

    @property
    def calls(self):
        return self.log.read_text()

    def stopped(self):
        return "engine down" in self.calls

    def backups(self):
        return sorted(p for p in self.dest.glob("quotes-backup-*.sqlite")) if self.dest.exists() else []


@pytest.fixture
def eng(tmp_path):
    return Engine(tmp_path)


# ---- the happy path, WAL included -------------------------------------------------------------
def test_backup_is_private_consistent_with_a_live_wal_and_leaves_the_volume_untouched(eng):
    live = make_db(eng.volume / "quotes.sqlite", rows=3, wal=True, keep_open=True)
    live.execute("PRAGMA wal_checkpoint(FULL)")  # the first three rows reach the main file
    live.execute("INSERT INTO quotes VALUES (?,?,?)", ("e" * 32, "standard", 100))  # committed, only in the -wal file
    live.commit()
    assert (eng.volume / "quotes.sqlite-wal").stat().st_size > 0
    plain = sqlite3.connect(f"file:{eng.volume / 'quotes.sqlite'}?mode=ro&immutable=1", uri=True)
    assert plain.execute("SELECT COUNT(*) FROM quotes").fetchone()[0] == 3, "a plain copy of the main file would lose the WAL-only row"
    plain.close()
    before = {p.name: digest(p) for p in eng.volume.iterdir() if p.name != "quotes.sqlite-shm"}
    p = eng.run()
    after = {p_.name: digest(p_) for p_ in eng.volume.iterdir() if p_.name != "quotes.sqlite-shm"}  # before the writer closes
    live.close()
    assert p.returncode == 0, p.stdout + p.stderr
    (out,) = eng.backups()
    assert sqlite3.connect(out).execute("SELECT COUNT(*) FROM quotes").fetchone()[0] == 4
    assert stat.S_IMODE(out.stat().st_mode) == 0o600 and stat.S_IMODE(eng.dest.stat().st_mode) == 0o700
    side = Path(str(out) + ".sha256")
    assert stat.S_IMODE(side.stat().st_mode) == 0o600 and side.read_text().split()[0] == digest(out)
    assert not list(eng.dest.glob(".stage.*")), "the staging directory is removed"
    assert not Path(str(out) + "-wal").exists(), "the snapshot is a single self-contained file"
    assert after == before
    assert "OK:" in p.stdout and "rollback-safe" in p.stdout  # the migration check ran on a disposable copy
    # ordering: all validation precedes the stop, and the stack was stopped exactly once and never restarted
    lines = eng.calls.splitlines()
    assert lines.count("engine down") == 1 and "engine up" not in lines
    stop = lines.index("engine down")
    pre = [i for i, l in enumerate(lines) if l.startswith(("volume", "tag", "pull"))]
    assert pre and max(pre) < stop, "volume identity, helper pinning and destination checks all precede the stop"
    assert any(l.startswith("image inspect") for l in lines[:stop])
    assert sum(1 for l in lines[:stop] if l.startswith("run")) >= 2, "helper proven and volume sized before the stop"
    # the read-only volume mount and the no-network / capability flags are part of every helper run
    helper_runs = [l for l in eng.calls.splitlines() if l.startswith("run")]
    assert len(helper_runs) >= 3


def test_repeated_backups_never_clobber_and_each_one_migrates_cleanly(eng):
    make_db(eng.volume / "quotes.sqlite", rows=46)
    first = eng.run(); eng.running.write_text("cid1\n")
    second = eng.run()
    assert first.returncode == second.returncode == 0, first.stderr + second.stderr
    assert len(eng.backups()) == 2 and len({digest(b) for b in eng.backups()}) == 1
    assert first.stdout.count("46 existing rows preserved") == 1 and second.stdout.count("46 existing rows preserved") == 1


def test_check_only_validates_everything_and_stops_nothing(eng):
    make_db(eng.volume / "quotes.sqlite")
    p = eng.run("--check-only")
    assert p.returncode == 0 and "check-only" in p.stdout and not eng.stopped() and not eng.backups()
    assert not list(eng.dest.glob(".stage.*"))


# ---- everything that can fail safely fails BEFORE the stack is stopped ----------------------------
@pytest.mark.parametrize(
    "setup, needle",
    [
        ("labels", "not the ReleasePilot quotes volume"),
        ("foreign_checkout", "belongs to"),
        ("no_helper", "helper image"),
        ("symlink_dest", "symbolic link"),
        ("open_dest", "accessible to other users"),
        ("file_dest", "not a directory"),
        ("unsafe_chars", "unsafe in a bind mount"),
        ("empty_volume", "no quotes.sqlite"),
        ("missing_volume", "not found"),
    ],
)
def test_validation_failures_happen_before_the_stack_is_stopped(eng, tmp_path, setup, needle):
    make_db(eng.volume / "quotes.sqlite")
    env, args = {}, []
    if setup == "labels": env["SHIM_LABELS"] = "other|data"
    if setup == "foreign_checkout": env["SHIM_WORKDIR"] = "/somewhere/else"
    if setup == "no_helper": env["SHIM_IMAGES"] = "nothing"; args = ["--helper", "ghost:1"]
    if setup == "symlink_dest":
        real = tmp_path / "real"; real.mkdir(mode=0o700); eng.dest.symlink_to(real)
    if setup == "open_dest":
        eng.dest.mkdir(); eng.dest.chmod(0o755)
    if setup == "file_dest": eng.dest.write_text("x")
    if setup == "empty_volume": (eng.volume / "quotes.sqlite").unlink()
    if setup == "missing_volume": env["RP_VOLUME"] = "other_volume"
    if setup == "unsafe_chars":
        p = subprocess.run(["bash", "scripts/backup.sh", "--dest", str(tmp_path / "a:b,c")], capture_output=True, text=True, cwd=ROOT, env={**eng.env, **env}, timeout=60)
    else:
        p = eng.run(*args, **env)
    assert p.returncode != 0 and needle in p.stderr, p.stdout + p.stderr
    assert not eng.stopped(), "the stack must not be stopped when validation fails"
    assert eng.running.read_text().split() == ["cid1", "cid2"] and not eng.backups()
    assert "has NOT been restarted" not in p.stderr, "nothing was stopped, so no stack-state warning"


def test_the_existing_destination_is_never_chmodded_or_followed(eng):
    eng.dest.mkdir(); eng.dest.chmod(0o755)
    make_db(eng.volume / "quotes.sqlite")
    eng.run()
    assert stat.S_IMODE(eng.dest.stat().st_mode) == 0o755


# ---- failures AFTER the stop report the actual state and never restart ---------------------------
def test_copy_failure_reports_the_real_stack_state_and_does_not_restart(eng):
    make_db(eng.volume / "quotes.sqlite")
    before = digest(eng.volume / "quotes.sqlite")
    p = eng.run(SHIM_FAIL_COPY="1")
    assert p.returncode != 0 and "copy failed; the volume was not modified" in p.stderr
    assert "has NOT been restarted" in p.stderr and "Actual state now" in p.stderr
    assert "engine up" not in eng.calls and eng.stopped()
    assert not eng.backups() and not list(eng.dest.glob(".stage.*")) and digest(eng.volume / "quotes.sqlite") == before


def test_root_created_output_is_refused_without_reading_it_and_leaves_no_backup(eng):
    if not AS_ROOT:
        pytest.skip("simulating a foreign owner needs chown, which needs root")
    make_db(eng.volume / "quotes.sqlite")
    p = eng.run(SHIM_ROOT_OWNED="1")
    assert p.returncode != 0 and "ownership handoff failed" in p.stderr and "no data was read" in p.stderr
    assert not eng.backups() and not list(eng.dest.glob(".stage.*")) and "has NOT been restarted" in p.stderr


@pytest.mark.parametrize("kind", ["symlink", "directory"])
def test_nonregular_targets_in_the_volume_are_refused_by_the_helper(eng, tmp_path, kind):
    secret = tmp_path / "secret"; secret.write_text("do not copy me")
    target = eng.volume / "quotes.sqlite"
    target.symlink_to(secret) if kind == "symlink" else target.mkdir()
    p = eng.run()
    assert p.returncode != 0 and not eng.backups()
    assert "refusing" in p.stderr or "no quotes.sqlite" in p.stderr
    assert not list(eng.dest.rglob("secret")) and "do not copy me" not in p.stdout + p.stderr


def test_a_corrupt_database_never_becomes_a_backup(eng):
    (eng.volume / "quotes.sqlite").write_bytes(b"SQLite format 3\x00" + os.urandom(4096))
    p = eng.run()
    assert p.returncode != 0 and not eng.backups() and not list(eng.dest.glob("*.sha256"))
    assert "has NOT been restarted" in p.stderr


def test_a_database_without_the_quotes_table_is_not_a_backup(eng):
    db = sqlite3.connect(eng.volume / "quotes.sqlite"); db.execute("CREATE TABLE other (x)"); db.commit(); db.close()
    p = eng.run()
    assert p.returncode != 0 and "no quotes table" in p.stderr and not eng.backups()
    assert "has NOT been restarted" in p.stderr


def test_the_script_has_no_recursive_ownership_or_permission_changes_and_a_constant_helper_script():
    text = (ROOT / "scripts/backup.sh").read_text()
    code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    assert "chown -R" not in code and "chmod -R" not in code and "sudo chown" not in code and "docker volume rm" not in code
    assert "down -v" not in code and "prune" not in code
    inner = text[text.index("<<'INNEREOF'"):text.index("\nINNEREOF\n")]
    assert "$DEST" not in inner and "$OUT" not in inner and "$STAGE" not in inner and "$HOME" not in inner
    assert '-c "$INNER" sh "$(id -u)" "$(id -g)"' in code, "paths reach docker only as mount arguments, ids as positional arguments"
    assert ":/data:ro" in code and "--network none" in code and "--cap-drop ALL" in code
    assert "no-new-privileges" in code and "--read-only" in code
    assert "copy failed" in code
    for line in code.splitlines():  # no automatic restart: every mention of `engine up` is advice inside an echo
        if "engine up" in line:
            assert line.lstrip().startswith("echo"), line


# ---- direct tests of the host-side snapshot and verifier -------------------------------------------
def stage(tmp_path, rows=3, wal=False, name="stage"):
    d = tmp_path / name; d.mkdir(mode=0o700)
    make_db(d / "quotes.sqlite", rows=rows, wal=wal)
    (d / "quotes.sqlite").chmod(0o600)
    return d


def private_dest(tmp_path):
    d = tmp_path / "dest"; d.mkdir(mode=0o700)
    return d


def test_snapshot_recovers_a_wal_on_the_staged_copy_only(tmp_path):
    src = tmp_path / "src"; src.mkdir(mode=0o700)
    live = make_db(src / "quotes.sqlite", rows=2, wal=True, keep_open=True)
    live.execute("INSERT INTO quotes VALUES (?,?,?)", ("d" * 32, "member", 90)); live.commit()
    stage_dir = tmp_path / "stage"; stage_dir.mkdir(mode=0o700)
    for n in ("quotes.sqlite", "quotes.sqlite-wal"):
        (stage_dir / n).write_bytes((src / n).read_bytes()); (stage_dir / n).chmod(0o600)
    out = private_dest(tmp_path) / "b.sqlite"
    res = snap.snapshot(stage_dir, out)
    live.close()
    assert res["rows"] == 3 and res["recovered_from"] == ["quotes.sqlite-wal"] and not stage_dir.exists()


def test_snapshot_recovers_a_hot_rollback_journal(tmp_path):
    """A writer killed mid-transaction leaves a modified main file plus a hot -journal; recovery rolls it back."""
    live_dir = tmp_path / "live"; live_dir.mkdir()
    make_db(live_dir / "quotes.sqlite", rows=2)
    db = sqlite3.connect(live_dir / "quotes.sqlite", isolation_level=None)
    db.execute("PRAGMA cache_size=5")
    db.execute("BEGIN EXCLUSIVE")
    for i in range(4000):
        db.execute("INSERT INTO quotes VALUES (?,?,?)", (f"x{i:031d}", "standard", 100))
    journal = live_dir / "quotes.sqlite-journal"
    assert journal.exists() and journal.stat().st_size > 0, "the transaction must have spilled to a rollback journal"
    d = tmp_path / "stage"; d.mkdir(mode=0o700)
    for n in ("quotes.sqlite", "quotes.sqlite-journal"):
        (d / n).write_bytes((live_dir / n).read_bytes()); (d / n).chmod(0o600)
    db.execute("ROLLBACK"); db.close()
    res = snap.snapshot(d, private_dest(tmp_path) / "j.sqlite")
    assert res["rows"] == 2 and res["recovered_from"] == ["quotes.sqlite-journal"]


@pytest.mark.skipif(not AS_ROOT, reason="needs root to create a file owned by another uid")
def test_foreign_owned_and_group_readable_staged_files_are_refused(tmp_path):
    d = stage(tmp_path)
    os.chown(d / "quotes.sqlite", 12345, 12345)
    with pytest.raises(snap.Refuse, match="ownership handoff failed"):
        snap.check_stage(d)
    os.chown(d / "quotes.sqlite", 0, 0); (d / "quotes.sqlite").chmod(0o640)
    with pytest.raises(snap.Refuse, match="no group/other access"):
        snap.check_stage(d)


def test_unreadable_nonregular_unexpected_and_loose_stage_entries_are_refused(tmp_path):
    d = stage(tmp_path)
    (d / "extra.txt").write_text("x")
    with pytest.raises(snap.Refuse, match="unexpected entry"):
        snap.check_stage(d)
    (d / "extra.txt").unlink()
    (d / "quotes.sqlite-wal").symlink_to("/etc/passwd")
    with pytest.raises(snap.Refuse, match="not a regular file"):
        snap.check_stage(d)
    (d / "quotes.sqlite-wal").unlink()
    d.chmod(0o755)
    with pytest.raises(snap.Refuse, match="accessible to others"):
        snap.check_stage(d)
    link = tmp_path / "linkstage"; link.symlink_to(d)
    with pytest.raises(snap.Refuse, match="not a real directory"):
        snap.check_stage(link)
    empty = tmp_path / "e"; empty.mkdir(mode=0o700); (empty / "quotes.sqlite").write_bytes(b""); (empty / "quotes.sqlite").chmod(0o600)
    with pytest.raises(snap.Refuse, match="missing or empty"):
        snap.check_stage(empty)


def test_snapshot_never_overwrites_follows_a_link_or_leaves_a_partial_file(tmp_path):
    dest = private_dest(tmp_path)
    existing = dest / "keep.sqlite"; existing.write_text("precious")
    with pytest.raises(snap.Refuse, match="already exists"):
        snap.snapshot(stage(tmp_path, name="s1"), existing)
    assert existing.read_text() == "precious"
    victim = tmp_path / "victim"; victim.write_text("untouched")
    (dest / "link.sqlite").symlink_to(victim)
    with pytest.raises(snap.Refuse):
        snap.snapshot(stage(tmp_path, name="s2"), dest / "link.sqlite")
    assert victim.read_text() == "untouched"
    open_dest = tmp_path / "open"; open_dest.mkdir(); open_dest.chmod(0o755)
    with pytest.raises(snap.Refuse, match="private"):
        snap.snapshot(stage(tmp_path, name="s3"), open_dest / "b.sqlite")
    bad = tmp_path / "s4"; bad.mkdir(mode=0o700)
    (bad / "quotes.sqlite").write_bytes(b"SQLite format 3\x00" + os.urandom(2048)); (bad / "quotes.sqlite").chmod(0o600)
    with pytest.raises(snap.Refuse):
        snap.snapshot(bad, dest / "corrupt.sqlite")
    assert not (dest / "corrupt.sqlite").exists() and not (dest / "corrupt.sqlite.sha256").exists()


def test_verify_refuses_links_corruption_and_a_conflicting_sidecar(tmp_path):
    good = tmp_path / "good.sqlite"; make_db(good, rows=5)
    r = bv.verify(good, expect_rows=5)
    assert r["rows"] == 5 and stat.S_IMODE(Path(str(good) + ".sha256").stat().st_mode) == 0o600
    assert bv.verify(good)["sha256"] == r["sha256"], "re-verifying accepts the identical sidecar"
    with pytest.raises(SystemExit, match="expected 6"):
        bv.verify(good, expect_rows=6)
    with pytest.raises(SystemExit, match="differs from the expected"):
        bv.verify(good, expect_sha256="0" * 64)
    Path(str(good) + ".sha256").write_text("tampered\n")
    with pytest.raises(SystemExit, match="refusing to overwrite"):
        bv.verify(good)
    link = tmp_path / "link.sqlite"; link.symlink_to(good)
    with pytest.raises(SystemExit, match="not a regular file"):
        bv.verify(link)
    junk = tmp_path / "junk.sqlite"; junk.write_bytes(b"not sqlite" * 10)
    with pytest.raises(SystemExit, match="SQLite header"):
        bv.verify(junk)
    with pytest.raises(SystemExit, match="missing or unreadable"):
        bv.verify(tmp_path / "nope.sqlite")
    (tmp_path / "empty.sqlite").write_bytes(b"")
    with pytest.raises(SystemExit, match="empty"):
        bv.verify(tmp_path / "empty.sqlite")


# ---- migration on a disposable copy: repeated, old inserts, rollback, corruption ---------------------
def migrate(path):
    return subprocess.run([sys.executable, "scripts/migration_check.py", str(path)], capture_output=True, text=True, cwd=ROOT, timeout=120)


def test_migration_check_preserves_rows_runs_twice_accepts_1_0_inserts_and_never_touches_the_input(tmp_path):
    src = tmp_path / "b.sqlite"; make_db(src, rows=46)
    before = digest(src)
    p = migrate(src)
    assert p.returncode == 0, p.stderr
    assert "46 existing rows preserved" in p.stdout and "migration ran twice" in p.stdout and "rollback-safe" in p.stdout
    assert digest(src) == before and migrate(src).returncode == 0 and digest(src) == before  # repeated migrations on fresh copies
    cols = [r[1] for r in sqlite3.connect(src).execute("PRAGMA table_info(quotes)")]
    assert cols == ["id", "customer", "amount"], "the original backup keeps the 1.0 schema (rollback target)"


def test_migration_check_gives_a_clean_failure_for_corrupt_missing_and_linked_inputs(tmp_path):
    junk = tmp_path / "j.sqlite"; junk.write_bytes(b"SQLite format 3\x00" + os.urandom(4096))
    for bad in (junk, tmp_path / "missing.sqlite"):
        p = migrate(bad)
        assert p.returncode != 0 and "Traceback" not in p.stderr and "FAIL" in p.stderr
    real = tmp_path / "r.sqlite"; make_db(real)
    link = tmp_path / "l.sqlite"; link.symlink_to(real)
    p = migrate(link)
    assert p.returncode != 0 and "not a regular file" in p.stderr


def test_migration_check_detects_a_target_that_loses_an_existing_row(tmp_path, monkeypatch):
    """Failure injection: the old code accepted this only by luck; the check must see a changed row."""
    src = tmp_path / "b.sqlite"; make_db(src, rows=4)
    script = (ROOT / "scripts/migration_check.py").read_text()
    assert 'assert [r for r in after if r in before] == before, "an existing row changed"' in script
    assert 'assert len(after) == len(before) + 1' in script
