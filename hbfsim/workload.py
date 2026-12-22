"""Does a workload need HBF? Run one step of it at real size and find out.

A workload from :mod:`workloads.serving` states what one step (say, one
decode iteration of a 405B model) must hold, read, write and compute, and how
long it may take. This module places that data, simulates a few real-size
layers of the step for every place the overflow could live, and answers two
questions in order:

1. Can HBF serve it? The data must fit, the step must meet its target with the
   stacks as hot as the load makes them, and the flash must last.
2. Does it need HBF? Not if one all-HBM package holds everything, and not if
   eight HBM stacks backed by host memory or an SSD meet the same target.

::

    import hbfsim

    result = hbfsim.run_workload("dense-decode", {"batch": 32})
    print(result.verdict)      # "needs-hbf", "offload-suffices", ...
    print(result.report())

To study your own application, describe it as a
:class:`workloads.serving.Demand` and pass that instead of a name.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
import json
import math
import os
from pathlib import Path
from typing import Any, Mapping, Sequence

from hbfsim import catalog
from hbfsim.limits import DEFAULT_SYSTEM, BandwidthLimits, bandwidth_limits
from hbfsim.results import format_value, render_table
from hbfsim.runner import prepare_output_directory
from hbfsim.session import describe, open_session
from hbfsim.workspace import HbfsimError
from hbfsim_client import Transaction
from workloads.serving import (
    WORKLOADS, Demand, Lifetime, Parameter, Placement, Workload, estimate, place, resolve,
)


# The default package with every slot holding HBM.
HBM_SYSTEM = "eight-stack-baseline"
HOT_START = "thermal-steady-state-start"

PAGE = 4096
CHUNK = 1 << 20
# HBM addresses wrap here: enough to use every channel and bank, and clear of
# the controller's reserved region on every profile.
HBM_WINDOW = 32 << 30
# One warm-up phase, then the phases that are measured.
SIMULATED_PHASES = 3


# What every comparison takes as given about the package and its service.
# None of the flash limits is an OCP value: the standard leaves endurance and
# read disturb to the product. 1e5 cycles and 1e6 reads are what HBFCostSim
# (arXiv 2612.03685, Table I) and FLINT (arXiv 2608.25062, Table 2) assume, 24 h
# at 85 C is the powered retention OCP HBF v0.7.0 asks for (Table 33), and 1.3
# is the write amplification arXiv 2611.11036 uses for KV data on HBF. Compute
# is half of the 17.5 dense FP8 PFLOPS NVIDIA lists for a Rubin GPU (Vera Rubin
# NVL72 specifications), the utilization FLINT assumes.
ASSUMPTIONS: dict[str, Parameter] = {
    "compute_pflops": Parameter(8.75, "PFLOPS (FP8) the package sustains"),
    "hbm_reserve": Parameter(0.10, "share of HBM kept for activations and the runtime"),
    "service_years": Parameter(5.0, "years the flash has to last"),
    "endurance_cycles": Parameter(1e5, "program/erase cycles a flash block survives"),
    "read_disturb_limit": Parameter(1e6, "page reads after which a block is rewritten"),
    "retention_hours": Parameter(24.0, "hours after which resident data is rewritten"),
    "write_amplification": Parameter(1.3, "bytes programmed per byte written"),
}


@dataclass(frozen=True)
class Offload:
    """Somewhere other than HBF that data can overflow to, behind eight HBM stacks."""

    label: str
    overlays: tuple[str | Path, ...]


OFFLOADS = (
    Offload("host LPDDR5X over NVLink-C2C", ("host-lpddr5x-c2c",)),
    Offload("host DRAM over PCIe 5", ("host-dram", "h200-nvl-host-dram-timing")),
    Offload("one NVMe SSD", ("nvme-ssd",)),
)

VERDICTS = {
    "needs-hbf": "needs HBF: no other single package serves it",
    "fits-hbm": "does not need HBF: it fits in HBM",
    "offload-suffices": "does not need HBF: offloading is fast enough",
    "too-big": "HBF cannot serve it: the data does not fit",
    "too-slow": "HBF cannot serve it: too slow",
    "wears-out": "HBF cannot serve it: the flash wears out",
}


@dataclass(frozen=True)
class Setup:
    """One way to hold the data, and the simulated time of one step on it."""

    label: str
    system: str | Path
    overlays: tuple[str | Path, ...]
    # Where the overflow lives: "HBF", "EXTERNAL", or "HBM" when nothing overflows.
    tier: str
    placement: Placement
    capacity_bytes: float = 0.0
    packages: int = 1
    options: Mapping[str, Any] = field(default_factory=dict)
    step_ms: float = math.nan

    @property
    def holds_data(self) -> bool:
        return self.placement.fits and self.placement.tier_resident_bytes <= self.capacity_bytes

    @property
    def slowdown(self) -> float:
        """Step time over the time available; at most 1 when the target is met.

        Besides its latency target, a step that arrives at a given rate has to
        finish before the next one is due.
        """

        demand = self.placement.demand
        return self.step_ms * max(1.0 / demand.target_ms, (demand.steps_per_second or 0.0) / 1000.0)

    @property
    def meets_target(self) -> bool:
        return self.slowdown <= 1.0

    @property
    def units_per_second_per_package(self) -> float:
        """Output of back-to-back steps."""

        return self.placement.demand.units_per_step / self.step_ms * 1000.0 / self.packages


@dataclass(frozen=True)
class WorkloadResult:
    """Everything one workload run found, and the verdict it supports."""

    name: str
    demand: Demand
    limits: BandwidthLimits
    # The HBF package at the temperature this load drives it to.
    hbf: Setup
    # The same package before it heats up, when heat is what slows ``hbf``.
    hbf_cool: Setup | None
    offloads: tuple[Setup, ...]
    all_hbm: Setup
    # What the HBF package waits for.
    bottleneck: str
    lifetime: Lifetime
    # The workload's parameters and ASSUMPTIONS, as resolved for this run.
    parameters: Mapping[str, Any]
    out_dir: Path

    @property
    def setups(self) -> tuple[Setup, ...]:
        cool = () if self.hbf_cool is None else (self.hbf_cool,)
        return (self.hbf, *cool, *self.offloads, self.all_hbm)

    @property
    def verdict(self) -> str:
        """One of :data:`VERDICTS`."""

        if not self.hbf.holds_data:
            return "too-big"
        if not self.hbf.meets_target:
            return "too-slow"
        if self.lifetime.years < self.parameters["service_years"]:
            return "wears-out"
        if self.all_hbm.packages == 1:
            return "fits-hbm"
        if any(setup.holds_data and setup.meets_target for setup in self.offloads):
            return "offload-suffices"
        return "needs-hbf"

    @property
    def needed_GBps_per_stack(self) -> float:
        """Sustained reads each HBF stack must deliver to finish a step on time."""

        return self.hbf.placement.tier_read_bytes / (self.demand.target_ms * 1e6) / self.limits.stacks

    @property
    def break_even_per_second(self) -> float | None:
        """Demand up to which HBF takes fewer packages than all-HBM.

        All-HBM needs a number of packages just to hold the data, however
        little is asked of it. ``None`` when steps arrive at a fixed rate.
        """

        if self.demand.steps_per_second is not None:
            return None
        return (self.all_hbm.packages - 1) * self.hbf.units_per_second_per_package

    # ---------------------------------------------------------------- output

    def row(self) -> dict[str, Any]:
        """One line of a comparison table."""

        return {
            "workload": self.name,
            "verdict": self.verdict,
            "target_ms": self.demand.target_ms,
            "hbf_ms": self.hbf.step_ms,
            "best_offload_ms": min((setup.step_ms for setup in self.offloads if setup.holds_data), default=None),
            "all_hbm_packages": self.all_hbm.packages,
            "flash_years": self.lifetime.years if math.isfinite(self.lifetime.years) else None,
        }

    def reasons(self) -> list[str]:
        """The verdict in sentences, each with the number behind it."""

        demand, hbf, life = self.demand, self.hbf, self.lifetime
        lines = []
        if not hbf.placement.fits:
            lines.append("the data that has to stay in HBM does not fit there")
        elif not hbf.holds_data:
            lines.append(f"{_size(hbf.placement.tier_resident_bytes)} overflow from HBM; "
                         f"HBF holds {_size(hbf.capacity_bytes)}")
        if hbf.placement.tier_read_bytes:
            lines.append(f"HBF needs {_ms(hbf.step_ms)} per {demand.step} against a target of "
                         f"{_ms(demand.target_ms)}, limited by {self.bottleneck}")
            if not hbf.meets_target:
                lines.append(self._remedy())
        if math.isfinite(life.years):
            lines.append(f"the flash lasts {life.years:.1f} years at this load, worn mostly by "
                         f"{life.largest_cause} (needed: {self.parameters['service_years']:g})")
        packages = self.all_hbm.packages
        lines.append(f"all-HBM takes {packages} package{'s' if packages > 1 else ''} to hold "
                     f"{_size(demand.resident_bytes)} at {_size(self.all_hbm.placement.hbm_bytes / packages)} each")
        for setup in self.offloads:
            speed = "fast enough" if setup.meets_target else f"{setup.slowdown:.1f}x too slow"
            room = "" if setup.holds_data else (f", {'but' if setup.meets_target else 'and'} it cannot hold "
                                                f"{_size(setup.placement.tier_resident_bytes)}")
            lines.append(f"{setup.label}: {speed}{room}")
        if self.verdict == "needs-hbf" and self.break_even_per_second:
            lines.append(f"HBF takes fewer packages than all-HBM up to {self.break_even_per_second:,.0f} "
                         f"{demand.unit}/s; above that, HBM bandwidth pays off")
        return lines

    def _remedy(self) -> str:
        """What the stack would need to meet the target."""

        needed, burst = self.needed_GBps_per_stack, self.limits.burst("read")
        text = f"it needs {needed:,.0f} GB/s from each stack"
        if needed > burst.GBps:
            return f"{text}; the {burst.label} stops at {burst.GBps:,.0f}"
        resistance = self.limits.required_resistance_c_per_w(needed)
        return text if resistance is None else (
            f"{text}, which takes {resistance:.2f} C/W or less between stack and coolant")

    def report(self) -> str:
        demand, shares = self.demand, self.hbf.placement.hbm_share
        back_to_back = demand.steps_per_second is None
        data = [[group.name, _size(group.resident_bytes), _size(group.read_bytes), _size(group.write_bytes),
                 f"{shares[group.name]:.0%}"] for group in demand.data]
        setups = [[setup.label, _size(setup.placement.tier_read_bytes), _ms(setup.step_ms),
                   "yes" if setup.meets_target else "no", "yes" if setup.holds_data else "no",
                   *([format_value(setup.units_per_second_per_package)] if back_to_back else [])]
                  for setup in self.setups]
        return "\n".join([
            f"{self.name}: {demand.title}",
            "HBF package: " + " + ".join(self.limits.configuration),
            "",
            render_table(["data", "size", f"read per {demand.step}", "written", "in HBM"], data),
            "",
            render_table(["overflow in", "read from it", "step", "fast enough", "holds it",
                          *([f"{demand.unit}/s/package"] if back_to_back else [])], setups),
            f"target: {_ms(demand.target_ms)} per {demand.step} ({demand.target_source})"
            + ("" if back_to_back else f", with one due every {_ms(1000.0 / demand.steps_per_second)}"),
            "",
            f"verdict: {VERDICTS[self.verdict]}",
            *(f"  - {reason}" for reason in self.reasons()),
        ])

    def as_dict(self) -> dict[str, Any]:
        """Plain data for ``result.json``."""

        demand, life = self.demand, self.lifetime
        return {
            "schema": {"name": "hbfsim.workload_result", "version": 1},
            "workload": self.name, "title": demand.title, "parameters": dict(self.parameters),
            "configuration": list(self.limits.configuration),
            "verdict": self.verdict, "reasons": self.reasons(),
            "step": {"name": demand.step, "unit": demand.unit, "units_per_step": demand.units_per_step,
                     "phases": demand.phases, "flops": demand.flops, "target_ms": demand.target_ms,
                     "target_source": demand.target_source, "steps_per_second": demand.steps_per_second},
            "data": [{"name": group.name, "resident_bytes": group.resident_bytes,
                      "read_bytes": group.read_bytes, "write_bytes": group.write_bytes,
                      "hbm_share_of_hbf_package": self.hbf.placement.hbm_share[group.name]}
                     for group in demand.data],
            "bottleneck": self.bottleneck,
            "needed_GBps_per_stack": self.needed_GBps_per_stack,
            "break_even_per_second": self.break_even_per_second,
            "setups": [{"label": setup.label, "tier": setup.tier, "packages": setup.packages,
                        "step_ms": setup.step_ms, "meets_target": setup.meets_target,
                        "holds_data": setup.holds_data, "capacity_bytes": setup.capacity_bytes,
                        "resident_bytes": setup.placement.tier_resident_bytes,
                        "read_bytes": setup.placement.tier_read_bytes,
                        "write_bytes": setup.placement.tier_write_bytes} for setup in self.setups],
            "flash_life": {"years": life.years if math.isfinite(life.years) else None,
                           "write_Bps": life.write_Bps, "read_disturb_Bps": life.read_disturb_Bps,
                           "retention_Bps": life.retention_Bps},
        }


def explain(name: str) -> str:
    """A catalog workload's question, parameters, sources and assumptions, as text."""

    entry = _entry(name)
    cells = [[key.replace("_", "-"), f"{parameter.default:g}" if isinstance(parameter.default, float)
              else str(parameter.default), parameter.help]
             for key, parameter in {**entry.parameters, **ASSUMPTIONS}.items()]
    return "\n".join([
        f"{entry.name}: {entry.summary}", entry.question, "",
        render_table(["parameter", "default", "meaning"], cells, left=3), "",
        "from public sources:", *(f"  - {source.claim}\n    {source.url}" for source in entry.sources),
        "assumed:", *(f"  - {text}" for text in entry.assumptions),
    ])


def _entry(name: str) -> Workload:
    try:
        return WORKLOADS[name]
    except KeyError:
        raise HbfsimError(f"unknown workload {name!r}; choose from {', '.join(WORKLOADS)}") from None


def _size(count: float) -> str:
    if not count:
        return "-"
    for unit, scale in (("TB", 1e12), ("GB", 1e9), ("MB", 1e6)):
        if count >= 0.9995 * scale:
            return f"{count / scale:.3g} {unit}"
    return f"{count / 1e3:.3g} KB"


def _ms(value: float) -> str:
    return f"{value / 1000:.3g} s" if value >= 999.5 else f"{value:.3g} ms"


# -------------------------------------------------------------- simulation

def _transfers(name: str, target: str, op: str, start: int, size: int) -> list[Transaction]:
    """``size`` contiguous bytes at ``start``, in transactions of at most one chunk."""

    window = HBM_WINDOW if target == "HBM" else None
    return [
        Transaction(id=f"{name}{offset // CHUNK}", target=target, op=op,
                    addr=(start + offset) % window if window else start + offset,
                    bytes=min(CHUNK, size - offset), issue_ns=0.0)
        for offset in range(0, size, CHUNK)
    ]


def _simulate(setup: Setup, compute_pflops: float, out_dir: Path) -> float:
    """Milliseconds one step takes.

    Phases are alike, so only the first few run, each at its real size and
    each after the one before it. The first one warms the queues up; the mean
    of the others stands for every phase. Several packages share each phase
    evenly and exchange data for free, which flatters that alternative.
    """

    placement, demand = setup.placement, setup.placement.demand
    count, parts = min(SIMULATED_PHASES, demand.phases), demand.phases * setup.packages

    def share(total: float) -> int:
        return math.ceil(total / parts / PAGE) * PAGE

    hbm_read, hbm_write = share(placement.hbm_read_bytes), share(placement.hbm_write_bytes)
    static, mutable = share(placement.tier_static_read_bytes), share(placement.tier_mutable_read_bytes)
    written = share(placement.tier_write_bytes)
    flash = setup.tier == "HBF"
    session: dict[str, Any] = {"enable_hbf": flash, "enable_external": setup.tier == "EXTERNAL"}
    if flash and static:
        values = describe(setup.system, setup.overlays, setup.options, scratch=out_dir)["values"]
        block_row = PAGE * math.prod(int(values[key]) for key in (
            "hbf-stacks", "hbf-channels", "hbf-dies-per-channel", "hbf-planes-per-die", "hbf-pages-per-block"))
        session["static_hbf_blocks_per_plane"] = math.ceil(static * count / block_row)
    if flash and mutable:
        session["initial_hbf_logical_pages"] = mutable * count // PAGE

    # Static data has its own address space on flash; elsewhere it shares one with the rest.
    static_target, mutable_target = ("HBF_STATIC", "HBF_LOGICAL") if flash else ("EXTERNAL", "EXTERNAL")
    mutable_base = 0 if flash else static * count
    written_base = mutable_base + mutable * count
    compute_ns = demand.flops / parts / (compute_pflops * 1e6)
    elapsed = []
    with open_session(setup.system, setup.overlays, setup.options, out_dir=out_dir / "session",
                      **session) as engine:
        for phase in range(count):
            hbm_base = phase * (hbm_read + hbm_write)
            elapsed.append(engine.run([
                *_transfers(f"{phase}-hbm-read-", "HBM", "R", hbm_base, hbm_read),
                *_transfers(f"{phase}-hbm-write-", "HBM", "W", hbm_base + hbm_read, hbm_write),
                *_transfers(f"{phase}-static-", static_target, "R", phase * static, static),
                *_transfers(f"{phase}-mutable-", mutable_target, "R", mutable_base + phase * mutable, mutable),
                *_transfers(f"{phase}-written-", mutable_target, "W", written_base + phase * written, written),
                Transaction(id=f"{phase}-compute", target="BARRIER", op=None, addr=0, bytes=0, issue_ns=0.0,
                            duration_ns=compute_ns),
            ], completions=False).elapsed_ns)
    steady = elapsed[1:] or elapsed
    return sum(steady) / len(steady) * demand.phases / 1e6


def _heat_share(placement: Placement, limits: BandwidthLimits, steps_per_second: float) -> float:
    """Average media power of the load over what the stacks can shed at their throttle temperature."""

    read, program = limits.value("thermal", "read"), limits.value("thermal", "program")
    if read is None or program is None:
        return 0.0
    seconds = (placement.tier_read_bytes / read + placement.tier_write_bytes / program) / limits.stacks / 1e9
    return seconds * steps_per_second


def _bottleneck(setup: Setup, limits: BandwidthLimits, *, hot: bool, compute_pflops: float) -> str:
    """The resource that would take longest over one step if each worked alone."""

    placement = setup.placement
    ceiling = limits.sustained if hot else limits.burst
    static, mapped, program = ceiling("read"), ceiling("read", page_mapped=True), ceiling("program")
    main = mapped if placement.tier_mutable_read_bytes > placement.tier_static_read_bytes else static
    values: dict[str, Any] = {}
    for path in (catalog.resolve("system", setup.system),
                 *(catalog.resolve("overlay", overlay) for overlay in setup.overlays)):
        values.update(catalog.parse_config(path))
    values.update(setup.options)
    hbm_GBps = math.prod(float(values[key]) for key in (
        "hbm-stacks", "hbm-channels", "hbm-channel-width-bits", "hbm-pin-rate-gbps", "hbm-bandwidth-efficiency")) / 8
    seconds = {
        "heat" if main.resource == "thermal" else f"HBF's {main.label}":
            (placement.tier_static_read_bytes / static.GBps
             + placement.tier_mutable_read_bytes / mapped.GBps) / limits.stacks,
        "flash programming": placement.tier_write_bytes / program.GBps / limits.stacks,
        "HBM bandwidth": (placement.hbm_read_bytes + placement.hbm_write_bytes) / hbm_GBps,
        "compute": placement.demand.flops / (compute_pflops * 1e6),
    }
    return max(seconds, key=lambda name: seconds[name])


def _plan(demand: Demand, system: str | Path, overlays: Sequence[str | Path], options: Mapping[str, Any],
          offloads: Sequence[Offload], limits: BandwidthLimits, hbm_reserve: float,
          scratch: Path) -> dict[str, Setup]:
    """Every setup to compare, with the data placed on each."""

    # Capacities as the engine resolves them. The L2P table comes out of HBM.
    package = describe(system, overlays, options, scratch=scratch)
    hbm = float(package["values"]["hbm-capacity-bytes"]) * (1.0 - hbm_reserve)
    hbm -= float(package["values"]["hbf-ctrl-dram-bytes"])
    all_hbm = float(describe(HBM_SYSTEM, scratch=scratch)["values"]["hbm-capacity-bytes"]) * (1.0 - hbm_reserve)
    packages = max(1, math.ceil(demand.resident_bytes / all_hbm))

    hbf = Setup("HBF", system, tuple(overlays), "HBF", place(demand, max(0.0, hbm)),
                float(package["hbf_logical_capacity_bytes"]), options=options)
    setups = {"hbf": hbf}
    if limits.value("thermal", "read") is not None:
        setups["hbf-hot"] = replace(hbf, label="HBF, throttled by heat", overlays=(*overlays, HOT_START))
    # With everything in one package's HBM there is nothing to offload.
    for number, offload in enumerate(offloads if packages > 1 else ()):
        values: dict[str, str] = {}
        for overlay in offload.overlays:
            values.update(catalog.parse_config(catalog.resolve("overlay", overlay)))
        setups[f"offload-{number}"] = Setup(
            offload.label, HBM_SYSTEM, tuple(offload.overlays), "EXTERNAL", place(demand, all_hbm),
            float(values["external-backing-capacity-bytes"]))
    setups["all-hbm"] = Setup(f"all HBM, {packages} package{'s' if packages > 1 else ''}", HBM_SYSTEM, (),
                              "HBM", place(demand, all_hbm * packages), packages=packages)
    return setups


def run_workload(workload: str | Workload | Demand, parameters: Mapping[str, Any] | None = None, *,
                 system: str | Path = DEFAULT_SYSTEM,
                 overlays: Sequence[str | Path] = (),
                 options: Mapping[str, Any] | None = None,
                 offloads: Sequence[Offload] = OFFLOADS,
                 out_dir: Path | None = None, overwrite: bool = False,
                 jobs: int | None = None) -> WorkloadResult:
    """Simulate one step of a workload on HBF and on its alternatives.

    ``parameters`` override the workload's own (batch, tokens, ...) and
    :data:`ASSUMPTIONS`; ``system``, ``overlays`` and ``options`` choose the HBF
    package as in :func:`hbfsim.run`. The alternatives always use eight HBM
    stacks: one package with an offload tier from ``offloads``, or as many
    packages as hold everything in HBM.
    """

    known: Mapping[str, Parameter] = {}
    if isinstance(workload, Demand):
        name = "custom"
    else:
        entry = workload if isinstance(workload, Workload) else _entry(workload)
        name, known = entry.name, entry.parameters
    try:
        values = resolve({**known, **ASSUMPTIONS}, parameters)
        demand = workload if isinstance(workload, Demand) else entry.demand({key: values[key] for key in known})
    except ValueError as error:
        raise HbfsimError(f"{name}: {error}") from None
    options = dict(options or {})
    if any(str(key).startswith("external-") for key in options):
        raise HbfsimError("external-* keys describe an offload tier, not the HBF package; "
                          "put them in an overlay file and compare against that")

    directory = prepare_output_directory(out_dir, "workload", overwrite=overwrite)
    limits = bandwidth_limits(system, overlays, options)
    plan = _plan(demand, system, overlays, options, offloads, limits, values["hbm_reserve"], directory)

    def simulate(key: str) -> Setup:
        (directory / key).mkdir(exist_ok=True)
        return replace(plan[key], step_ms=_simulate(plan[key], values["compute_pflops"], directory / key))

    workers = jobs or max(1, min(len(plan), (os.cpu_count() or 2) // 2))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        done = dict(zip(plan, pool.map(simulate, plan)))

    # A load that makes more heat than the stacks can shed ends up throttled.
    cool = done["hbf"]
    hot = _heat_share(cool.placement, limits, demand.steps_per_second or 1000.0 / cool.step_ms) > 1.0
    hbf = done["hbf-hot"] if hot else cool
    steps_per_second = demand.steps_per_second or 1000.0 / hbf.step_ms
    result = WorkloadResult(
        name=name, demand=demand, limits=limits, hbf=hbf,
        hbf_cool=replace(cool, label="HBF, before it heats up") if hot else None,
        offloads=tuple(setup for key, setup in done.items() if key.startswith("offload-")),
        all_hbm=done["all-hbm"],
        bottleneck=_bottleneck(cool, limits, hot=hot, compute_pflops=values["compute_pflops"]),
        lifetime=estimate(
            read_Bps=cool.placement.tier_read_bytes * steps_per_second,
            write_Bps=cool.placement.tier_write_bytes * steps_per_second,
            resident_bytes=cool.placement.tier_resident_bytes,
            raw_bytes=limits.raw_bytes_per_stack * limits.stacks,
            pages_per_block=int(limits.geometry["hbf-pages-per-block"]),
            **{key: values[key] for key in (
                "endurance_cycles", "read_disturb_limit", "retention_hours", "write_amplification")}),
        parameters=values, out_dir=directory,
    )
    (directory / "result.json").write_text(json.dumps(result.as_dict(), indent=2) + "\n", encoding="utf-8")
    return result
