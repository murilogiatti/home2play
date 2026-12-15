"""Physical headroom and Linux memory stalls. Swap (including zram) is not extra RAM."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


def physical_memory(meminfo: str | None = None) -> tuple[int, int] | None:
    """Available and total RAM in bytes. Ignore incomplete or inconsistent samples."""
    try:
        if meminfo is None:
            meminfo = Path("/proc/meminfo").read_text(encoding="ascii")
        fields = {}
        for line in meminfo.splitlines():
            key, _, value = line.partition(":")
            if key in ("MemAvailable", "MemTotal"):
                amount, unit = value.split()
                if unit != "kB":
                    return None
                fields[key] = int(amount) * 1024
        available, total = fields["MemAvailable"], fields["MemTotal"]
    except (OSError, ValueError, KeyError):
        return None
    return (available, total) if total > 0 and 0 <= available <= total else None


def memory_stalls() -> float | None:
    """Percentage of time with at least one task stalled on memory over the last 10 s."""
    try:
        for line in Path("/proc/pressure/memory").read_text(encoding="ascii").splitlines():
            if line.startswith("some "):
                for field in line.split():
                    if field.startswith("avg10="):
                        value = float(field[6:])
                        return value if 0 <= value <= 100 else None
    except (OSError, ValueError):
        pass
    return None


@dataclass
class CachePressure:
    """Two consecutive samples to switch. Use a wider recovery margin to avoid thrashing."""

    reduced: bool = False
    pending: bool = False

    def update(self, ram: tuple[int, int] | None, stalls: float | None) -> bool:
        # Reserve 1/8 of RAM for bursts (2 GiB on 16 GiB), or react to 100 ms stalled per 10 s.
        # Recover at twice the headroom and half the stall rate. Missing PSI is common.
        low = ram is not None and ram[0] * 8 < ram[1]
        healthy = ram is not None and ram[0] * 4 >= ram[1]
        change = (
            healthy and (stalls is None or stalls < 0.5)
            if self.reduced else low or (stalls is not None and stalls >= 1)
        )
        if change and self.pending:
            self.reduced = not self.reduced
            self.pending = False
        else:
            self.pending = change
        return self.reduced
