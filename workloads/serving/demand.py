"""What one step of a workload asks of the memory system, and where it goes.

A :class:`Demand` is hardware-independent: groups of data with their size and
the bytes one step reads and writes, the compute of the step, and the latency
it must meet. :func:`place` then fills HBM with the busiest bytes first; the
rest is the capacity tier's problem, whichever device that tier is.

Any application can be described this way. The LLM-serving ones that ship with
HBFSim are in :mod:`workloads.serving.catalog`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True)
class DataGroup:
    """Data that is placed as one kind, e.g. all routed experts of a model."""

    name: str
    # Bytes that must exist somewhere on the package.
    resident_bytes: float
    # Bytes one step moves. Reading everything once makes read == resident.
    read_bytes: float = 0.0
    write_bytes: float = 0.0
    # Written while serving, so on flash it needs the FTL. Weights are not.
    mutable: bool = False
    # Must stay in HBM, e.g. the KV cache of sequences that are decoding.
    pinned: bool = False

    def __post_init__(self) -> None:
        if min(self.resident_bytes, self.read_bytes, self.write_bytes) < 0:
            raise ValueError(f"data group {self.name!r} has a negative size")
        if self.write_bytes and not self.mutable:
            raise ValueError(f"data group {self.name!r} is written but not marked mutable")

    @property
    def traffic_per_byte(self) -> float:
        if not self.resident_bytes:
            return 0.0
        return (self.read_bytes + self.write_bytes) / self.resident_bytes


@dataclass(frozen=True)
class Demand:
    """One step of a workload, before any placement decision."""

    title: str
    # What a step is ("decode iteration") and what it yields ("tokens").
    step: str
    unit: str
    units_per_step: float
    # Parts that run one after another, e.g. model layers. A step's bytes and
    # compute are spread evenly over them, and within one part memory traffic
    # and compute overlap.
    phases: int
    data: tuple[DataGroup, ...]
    flops: float
    # A step must finish within this time.
    target_ms: float
    target_source: str
    # Steps per second the workload arrives with; None = back to back.
    steps_per_second: float | None = None

    def __post_init__(self) -> None:
        if self.phases < 1:
            raise ValueError("a step needs at least one phase")
        if self.target_ms <= 0:
            raise ValueError("the latency target must be positive")
        if len({group.name for group in self.data}) != len(self.data):
            raise ValueError("data groups need distinct names")

    @property
    def resident_bytes(self) -> float:
        return sum(group.resident_bytes for group in self.data)


@dataclass(frozen=True)
class Placement:
    """Share of each data group in HBM; the rest lives in the capacity tier."""

    demand: Demand
    hbm_bytes: float
    hbm_share: Mapping[str, float]

    def _sum(self, attribute: str, *, hbm: bool, mutable: bool | None = None) -> float:
        total = 0.0
        for group in self.demand.data:
            if mutable is not None and group.mutable != mutable:
                continue
            share = self.hbm_share[group.name]
            total += getattr(group, attribute) * (share if hbm else 1.0 - share)
        return total

    @property
    def fits(self) -> bool:
        """Whether every pinned group found room in HBM."""

        return all(self.hbm_share[group.name] >= 1.0
                   for group in self.demand.data if group.pinned)

    @property
    def hbm_read_bytes(self) -> float:
        return self._sum("read_bytes", hbm=True)

    @property
    def hbm_write_bytes(self) -> float:
        return self._sum("write_bytes", hbm=True)

    @property
    def tier_resident_bytes(self) -> float:
        return self._sum("resident_bytes", hbm=False)

    @property
    def tier_static_read_bytes(self) -> float:
        """Immutable data read from the capacity tier: weights."""

        return self._sum("read_bytes", hbm=False, mutable=False)

    @property
    def tier_mutable_read_bytes(self) -> float:
        """Data behind the FTL on flash: KV cache."""

        return self._sum("read_bytes", hbm=False, mutable=True)

    @property
    def tier_read_bytes(self) -> float:
        return self.tier_static_read_bytes + self.tier_mutable_read_bytes

    @property
    def tier_write_bytes(self) -> float:
        return self._sum("write_bytes", hbm=False)


def place(demand: Demand, hbm_bytes: float) -> Placement:
    """Fill ``hbm_bytes`` of HBM: pinned data, then the most traffic per byte.

    Groups may be split. For a static placement this minimises the bytes left
    to the capacity tier. Mutable data wins ties, which keeps writes off flash.
    """

    if hbm_bytes < 0:
        raise ValueError("the HBM budget must not be negative")
    order = sorted(demand.data, key=lambda group: (
        not group.pinned, -group.traffic_per_byte, not group.mutable))
    free, shares = float(hbm_bytes), {}
    for group in order:
        taken = min(free, group.resident_bytes)
        free -= taken
        shares[group.name] = taken / group.resident_bytes if group.resident_bytes else 1.0
    return Placement(demand, float(hbm_bytes), shares)
