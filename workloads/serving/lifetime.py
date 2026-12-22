"""How long flash lasts under a workload: arithmetic, not simulation.

The engine replays milliseconds; wear takes years. Three things consume
program/erase cycles, and all three are linear in time:

- **writes**: every byte the host programs, times the FTL's write amplification;
- **read disturb**: a block is rewritten after a fixed number of page reads, so
  reading ``B`` bytes costs ``B * pages_per_block / limit`` bytes of writing;
- **retention**: resident data is rewritten once per retention interval.

Rewrites go to fresh blocks and wear is assumed level over the whole device,
which is the best an FTL can do.
"""

from __future__ import annotations

from dataclasses import dataclass


SECONDS_PER_YEAR = 365.25 * 86400.0


@dataclass(frozen=True)
class Lifetime:
    """Bytes programmed per second by cause, and the years until wear-out."""

    write_Bps: float
    read_disturb_Bps: float
    retention_Bps: float
    # What the flash can absorb in total: raw capacity times endurance.
    budget_bytes: float

    @property
    def years(self) -> float:
        programmed = self.write_Bps + self.read_disturb_Bps + self.retention_Bps
        return self.budget_bytes / programmed / SECONDS_PER_YEAR if programmed else float("inf")

    @property
    def largest_cause(self) -> str:
        causes = {"writes": self.write_Bps, "read disturb": self.read_disturb_Bps,
                  "retention": self.retention_Bps}
        return max(causes, key=lambda name: causes[name])


def estimate(*, read_Bps: float, write_Bps: float, resident_bytes: float, raw_bytes: float,
             pages_per_block: int, endurance_cycles: float, read_disturb_limit: float,
             retention_hours: float, write_amplification: float) -> Lifetime:
    """Flash lifetime under a steady load on ``raw_bytes`` of flash."""

    if min(raw_bytes, endurance_cycles, read_disturb_limit, retention_hours) <= 0:
        raise ValueError("flash capacity, endurance, read-disturb limit and retention must be positive")
    return Lifetime(
        write_Bps=write_Bps * write_amplification,
        read_disturb_Bps=read_Bps * pages_per_block / read_disturb_limit,
        retention_Bps=resident_bytes / (retention_hours * 3600.0),
        budget_bytes=endurance_cycles * raw_bytes,
    )
