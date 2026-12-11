import difflib
from filelock import FileLock
from . import ledger
from .core import BUG, FIX, PRICE, atomic, digest, folder, home, target_version


def patch():
    return "".join(
        difflib.unified_diff(
            BUG.splitlines(True),
            FIX.splitlines(True),
            "a/target-app/frontend/price.js",
            "b/target-app/frontend/price.js",
        )
    )


def apply_reviewed(run):
    with FileLock(str(home() / "display.lock"), timeout=5):
        p = ledger.get(run)["proposal"]
        if (
            p["action"] != "apply_display"
            or p["origin"] != "live"
            or p["diff_sha256"] != digest(patch())
            or (folder(run) / "display.diff").read_text() != patch()
        ):
            raise ValueError("Patch identity changed")
        phase = ledger.claim(run, p)
        if phase == "done":
            return ledger.get(run)["result"]
        src = PRICE.read_text()
        if src == FIX:
            result = "already_corrected"
        elif src != BUG or target_version() != p["target_id"] or phase != "execute":
            result = "precondition_changed"
        else:
            atomic(PRICE, FIX)
            # Frontend is read by an unprivileged Nginx worker on Linux.
            PRICE.chmod(0o644)
            result = "applied"
        return ledger.finish(run, result)


def reset():
    with FileLock(str(home() / "display.lock"), timeout=5):
        if PRICE.read_text() == BUG:
            return "already_seeded"
        if PRICE.read_text() != FIX:
            raise ValueError("User-edited display source; reset refused")
        atomic(PRICE, BUG)
        PRICE.chmod(0o644)
        return "seeded"
