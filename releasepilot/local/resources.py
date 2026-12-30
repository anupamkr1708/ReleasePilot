"""Linux /proc readings for the host and the one server process. Read only."""

from __future__ import annotations

import threading
from dataclasses import asdict, dataclass
from pathlib import Path

PROC = Path("/proc")
COMPETING = ("llama-server", "llama-cli", "chrome", "chromium", "chrome-headless", "headless_shell")


def _fields(path: Path) -> dict[str, int]:
    """`Name:   123 kB` lines as integers. Missing or unreadable files give an empty result."""
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return {}
    out: dict[str, int] = {}
    for line in lines:
        name, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            out[name] = int(parts[0])
    return out


def memory() -> dict[str, int]:
    """MiB. `swap_used` is system wide, so other programs can move it too."""
    m = _fields(PROC / "meminfo")
    return {
        "total": m.get("MemTotal", 0) // 1024,
        "available": m.get("MemAvailable", 0) // 1024,
        "swap_total": m.get("SwapTotal", 0) // 1024,
        "swap_used": (m.get("SwapTotal", 0) - m.get("SwapFree", 0)) // 1024,
    }


def competing_processes(exclude: tuple[int, ...] = ()) -> list[tuple[int, str]]:
    """Browsers and inference processes that would share the 4 GiB budget. Never signals them."""
    found = []
    for entry in PROC.glob("[0-9]*"):
        try:
            name = (entry / "comm").read_text().strip()
        except OSError:
            continue
        if name.startswith(COMPETING) and int(entry.name) not in exclude:
            found.append((int(entry.name), name))
    return sorted(found)


@dataclass
class Usage:
    samples: int = 0
    min_available_mib: int = 0
    start_swap_used_mib: int = 0
    max_swap_used_mib: int = 0
    peak_rss_mib: int = 0
    peak_process_swap_mib: int = 0

    def report(self) -> dict[str, int]:
        return {**asdict(self), "swap_growth_mib": self.max_swap_used_mib - self.start_swap_used_mib}


class Sampler:
    """Polls while running. `low` latches once available memory drops below the floor."""

    def __init__(self, floor_mib: int, interval: float = 0.2):
        start = memory()
        self.floor, self.interval = floor_mib, interval
        self.usage = Usage(
            min_available_mib=start["available"],
            start_swap_used_mib=start["swap_used"],
            max_swap_used_mib=start["swap_used"],
        )
        self.pid: int | None = None
        self.low = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def sample(self) -> None:
        now, u = memory(), self.usage
        u.samples += 1
        u.min_available_mib = min(u.min_available_mib, now["available"])
        u.max_swap_used_mib = max(u.max_swap_used_mib, now["swap_used"])
        if now["total"] and now["available"] < self.floor:
            self.low.set()
        if self.pid:
            s = _fields(PROC / str(self.pid) / "status")
            u.peak_rss_mib = max(u.peak_rss_mib, s.get("VmHWM", 0) // 1024)
            u.peak_process_swap_mib = max(u.peak_process_swap_mib, s.get("VmSwap", 0) // 1024)

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            self.sample()

    def __enter__(self) -> Sampler:
        self.sample()
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        self.sample()
