#!/usr/bin/env python3
"""Turn the helper's staged copy of the quotes volume into ONE consistent, private backup file.

    .venv/bin/python scripts/backup_snapshot.py STAGE_DIR FINAL_PATH

Why this exists (1.3, P0.1). `cp quotes.sqlite` alone is unsafe if the database has a write-ahead log
or a hot rollback journal, because the main file may lack committed pages. The helper therefore
copies the main file AND any `-wal` / `-journal` sidecar into a private staging directory. This
script then lets SQLite itself recover on that COPY and writes a clean snapshot with the online
backup API. The volume is never opened for writing; the staged copy is thrown away.

Fail-closed rules, each an exit-1 message that says what to do:
  * STAGE_DIR must be a real directory (not a link), owned by this user, mode 0700;
  * every entry in it is a regular, non-link file owned by this user with no group/other access
    (a root-owned file from the Docker helper means the ownership handoff failed: nothing is read);
  * only the expected names are present; FINAL_PATH must not exist and its directory is private;
  * the snapshot must pass integrity_check and hold exactly the rows the recovered copy holds.
FINAL_PATH is created exclusively (O_EXCL, O_NOFOLLOW) with mode 0600. Nothing is chmod-ed
recursively, nothing follows a link, and an existing file is never overwritten.
"""
import hashlib
import os
import sqlite3
import stat
import sys
from pathlib import Path

NAMES = ("quotes.sqlite", "quotes.sqlite-wal", "quotes.sqlite-journal")
sys.path.insert(0, str(Path(__file__).resolve().parent))
import backup_verify  # noqa: E402


class Refuse(Exception):
    """A fail-closed refusal. The message says why and what to do."""


def _lstat(path):
    try:
        return os.lstat(path)
    except OSError as exc:
        raise Refuse(f"cannot stat {path}: {exc.strerror}") from None


def check_stage(stage):
    stage = Path(stage)
    st = _lstat(stage)
    if not stat.S_ISDIR(st.st_mode):
        raise Refuse(f"{stage} is not a real directory (a link or a file); refusing to read it")
    if st.st_uid != os.geteuid():
        raise Refuse(f"{stage} is owned by uid {st.st_uid}, not you; refusing to read it")
    if st.st_mode & 0o077:
        raise Refuse(f"{stage} is accessible to others (mode {oct(st.st_mode & 0o777)}); it must be 0700")
    present = {}
    for entry in os.scandir(stage):
        if entry.name not in NAMES:
            raise Refuse(f"unexpected entry {entry.name!r} in the staging directory; refusing to continue")
        fst = _lstat(entry.path)
        if not stat.S_ISREG(fst.st_mode):
            raise Refuse(f"{entry.name} is not a regular file (link, device or directory); the helper copy is unsafe")
        if fst.st_uid != os.geteuid():
            raise Refuse(
                f"{entry.name} is owned by uid {fst.st_uid}, not you. The Docker helper's ownership handoff failed; "
                "no data was read. The volume is untouched: re-run scripts/backup.sh"
            )
        if fst.st_mode & 0o077:
            raise Refuse(f"{entry.name} has mode {oct(fst.st_mode & 0o777)}; expected no group/other access")
        present[entry.name] = fst.st_size
    if "quotes.sqlite" not in present or present["quotes.sqlite"] == 0:
        raise Refuse("quotes.sqlite is missing or empty in the staged copy; the volume holds no database to back up")
    return present


def snapshot(stage, final):
    stage, final = Path(stage), Path(final)
    present = check_stage(stage)
    parent = _lstat(final.parent)
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid() or parent.st_mode & 0o077:
        raise Refuse(f"destination directory {final.parent} must be a real, private (0700) directory you own")
    try:
        fd = os.open(final, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        raise Refuse(f"{final} already exists; backups are never overwritten") from None
    os.close(fd)
    made_ok = False
    try:
        # Recovery happens on the staged COPY (WAL replay / hot-journal rollback) in its private directory.
        src = sqlite3.connect(stage / "quotes.sqlite", timeout=5)
        try:
            src.execute("PRAGMA busy_timeout=5000")
            if src.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise Refuse("the recovered copy fails quick_check; the volume is not backed up. Keep the volume, report this")
            if src.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='quotes'").fetchone() is None:
                raise Refuse("the recovered copy has no quotes table; this is not a ReleasePilot database. The volume is untouched")
            copied_rows = src.execute("SELECT COUNT(*) FROM quotes").fetchone()[0]
            dst = sqlite3.connect(final)
            try:
                src.backup(dst)
                dst.execute("PRAGMA journal_mode=DELETE")  # a single self-contained file, no sidecar to lose
                dst.commit()
            finally:
                dst.close()
        except sqlite3.Error as exc:
            raise Refuse(f"SQLite could not read the staged copy ({type(exc).__name__}: {exc}); the volume is untouched") from None
        finally:
            src.close()
        os.chmod(final, 0o600)
        result = backup_verify.verify(final, expect_rows=copied_rows)
        result["recovered_from"] = sorted(n for n in present if n != "quotes.sqlite")
        made_ok = True
        return result
    except SystemExit as exc:  # backup_verify reports through SystemExit
        raise Refuse(str(exc)) from None
    finally:
        if not made_ok:
            final.unlink(missing_ok=True)
            Path(str(final) + ".sha256").unlink(missing_ok=True)
        # The staged copy is disposable. Remove only the entries we allowed, then the empty directory.
        for name in NAMES:
            (stage / name).unlink(missing_ok=True)
        try:
            stage.rmdir()
        except OSError:
            pass


def main(argv):
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        out = snapshot(argv[1], argv[2])
    except Refuse as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    extra = f"; recovered with {', '.join(out['recovered_from'])} present" if out["recovered_from"] else ""
    print(f"ok snapshot {argv[2]}: {out['rows']} quote rows, {out['bytes']} bytes, sha256 {out['sha256'][:16]}...{extra}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
