"""What bounds one HBF stack, before simulating anything.

``build/hbfsim --describe-system`` reports what each resource of a resolved
configuration could carry if every other one were free. The smallest value is
the ceiling of any steady stream. This module names it, the config keys that
move it, and what the cooling would have to do to sustain it::

    import hbfsim

    limits = hbfsim.bandwidth_limits("4hbm-4hbf", ["hbfcostsim"])
    print(limits.burst("read"))       # Ceiling(resource='interface', GBps=1536.0)
    print(limits.sustained("read"))   # Ceiling(resource='thermal', GBps=663.1944444)

A simulated run can be slower than its ceiling (queueing, GC, access
pattern), never faster.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
import io
import json
from pathlib import Path
import tempfile
from typing import Any, Mapping, Sequence

from hbfsim import catalog
from hbfsim.results import render_table
from hbfsim.session import describe
from hbfsim.workspace import HbfsimError


@dataclass(frozen=True)
class Resource:
    """One thing a page has to pass through, and the keys that size it."""

    label: str
    keys: str


# In the order a page read meets them, media first.
RESOURCES: dict[str, Resource] = {
    "array": Resource("NAND array", "hbf-dies-per-channel, hbf-planes-per-die, hbf-read-ns, hbf-program-ns"),
    "sequencer": Resource("Die command issue", "hbf-flash-tsu-issue-ns"),
    "ecc": Resource("ECC engines", "hbf-ecc-decode-raw-bw, hbf-ecc-encode-raw-bw"),
    "raw_channel": Resource("Raw channels", "hbf-channel-bw"),
    "tsv": Resource("TSVs", "hbf-tsv-bw"),
    "logic_sram": Resource("Base-die SRAM", "hbf-logic-sram-bw"),
    "interface": Resource("UCIe interface", "hbf-speed-grade, hbf-channels"),
    "credits": Resource("Page-read credits", "hbf-page-read-queue-depth-per-stack"),
    "mapping_lookup": Resource("L2P lookups *", "hbf-mapping-compute-workers, hbf-ctrl-dram-issue-ns"),
    "thermal": Resource("Heat, once hot", "hbf-thermal-resistance-c-per-w, hbf-thermal-read-energy-pj-per-bit"),
}
DIRECTIONS = ("read", "program")
# The full-size topology profile: explicit geometry and the thermal model on.
DEFAULT_SYSTEM = "4hbm-4hbf"


@dataclass(frozen=True)
class Ceiling:
    """The binding resource of one direction and its payload rate per stack."""

    resource: str
    GBps: float

    @property
    def label(self) -> str:
        return "heat" if self.resource == "thermal" else RESOURCES[self.resource].label.rstrip(" *")


@dataclass(frozen=True)
class BandwidthLimits:
    """Per-stack ceilings of one resolved configuration, in payload GB/s."""

    configuration: tuple[str, ...]
    geometry: Mapping[str, str] = field(repr=False)
    engine: Mapping[str, Any] = field(repr=False)

    @property
    def stacks(self) -> int:
        return int(self.geometry["hbf-stacks"])

    @property
    def raw_bytes_per_stack(self) -> int:
        product = 1
        for key in ("hbf-channels", "hbf-dies-per-channel", "hbf-planes-per-die",
                    "hbf-blocks-per-plane", "hbf-pages-per-block", "hbf-page-size"):
            product *= int(self.geometry[key])
        return product

    def value(self, resource: str, direction: str) -> float | None:
        """One resource's ceiling, or ``None`` where it does not apply."""

        if direction not in DIRECTIONS:
            raise HbfsimError(f"direction must be one of {', '.join(DIRECTIONS)}, got {direction!r}")
        value = self.engine[direction].get(resource)
        return None if value is None else float(value)

    def _lowest(self, direction: str, resources: Sequence[str]) -> Ceiling:
        candidates = [(self.value(name, direction), name) for name in resources]
        rate, name = min((value, name) for value, name in candidates if value is not None)
        return Ceiling(name, rate)

    def burst(self, direction: str = "read", *, page_mapped: bool = False) -> Ceiling:
        """The ceiling of a cool stack.

        ``page_mapped`` adds the host's L2P lookups, which data behind the
        page-level FTL (``HBF_LOGICAL``) needs and static data does not.
        """

        skipped = {"thermal"} | (set() if page_mapped else {"mapping_lookup"})
        return self._lowest(direction, [name for name in RESOURCES if name not in skipped])

    def sustained(self, direction: str = "read", *, page_mapped: bool = False) -> Ceiling:
        """The ceiling once the stack has reached its throttle temperature."""

        burst = self.burst(direction, page_mapped=page_mapped)
        thermal = self.value("thermal", direction)
        return burst if thermal is None or thermal >= burst.GBps else Ceiling("thermal", thermal)

    def media_power_w(self, GBps: float, direction: str = "read") -> float | None:
        """Media power of one stack moving ``GBps``; ``None`` without a thermal model."""

        thermal = self.value("thermal", direction)
        if thermal is None:
            return None
        return float(self.engine["thermal"]["light_budget_w"]) * GBps / thermal

    def required_resistance_c_per_w(self, GBps: float, direction: str = "read") -> float | None:
        """Largest stack-to-coolant resistance that sustains ``GBps`` unthrottled."""

        power = self.media_power_w(GBps, direction)
        if power is None:
            return None
        thermal = self.engine["thermal"]
        headroom = float(thermal["throttle_c"]) - float(thermal["boundary_c"])
        return headroom / (power + float(thermal["static_power_w"]))

    # ---------------------------------------------------------------- output

    def as_dict(self) -> dict[str, Any]:
        """The whole report as plain data (``hbfsim limits --format json``)."""

        report: dict[str, Any] = {
            "configuration": list(self.configuration),
            "unit": "payload GB/s per stack, each resource alone",
            "stacks": self.stacks,
            "raw_bytes_per_stack": self.raw_bytes_per_stack,
            "resources": {
                name: {direction: self.value(name, direction) for direction in DIRECTIONS}
                for name in RESOURCES
            },
        }
        for direction in DIRECTIONS:
            burst, sustained = self.burst(direction), self.sustained(direction)
            report[direction] = {
                "burst": {"resource": burst.resource, "GBps": burst.GBps},
                "sustained": {"resource": sustained.resource, "GBps": sustained.GBps},
                "burst_media_power_w": self.media_power_w(burst.GBps, direction),
                "resistance_to_sustain_burst_c_per_w":
                    self.required_resistance_c_per_w(burst.GBps, direction),
            }
        mapped = self.burst("read", page_mapped=True)
        report["page_mapped_read"] = {"resource": mapped.resource, "GBps": mapped.GBps}
        return report

    def _cells(self) -> list[list[str]]:
        rows = []
        for name, resource in RESOURCES.items():
            values = [self.value(name, direction) for direction in DIRECTIONS]
            if any(value is not None for value in values):
                rows.append([resource.label, *(_rate(value) for value in values), resource.keys])
        return rows

    def table(self, style: str = "text") -> str:
        headers = ["GB/s per stack", "read", "program", "set by"]
        if style == "json":
            return json.dumps(self.as_dict(), indent=2)
        if style == "csv":
            buffer = io.StringIO()
            writer = csv.writer(buffer, lineterminator="\n")
            writer.writerow(["resource", "read_GBps", "program_GBps", "config_keys"])
            for name, resource in RESOURCES.items():
                writer.writerow([name, *(self.value(name, d) for d in DIRECTIONS), resource.keys])
            return buffer.getvalue().rstrip("\n")
        # The key list reads better flush left, so it is appended to the rates.
        cells = self._cells()
        if style == "markdown":
            return render_table(headers, cells, style=style)
        body = render_table(headers[:3], [row[:3] for row in cells]).splitlines()
        notes = [headers[3], "-" * len(headers[3]), *(row[3] for row in cells)]
        width = max(len(line) for line in body)
        return "\n".join(f"{line.ljust(width)}  {note}" for line, note in zip(body, notes))

    def summary(self) -> str:
        """Which limit binds, in sentences."""

        lines = []
        for direction in DIRECTIONS:
            burst, sustained = self.burst(direction), self.sustained(direction)
            lines.append(f"{direction:<8} burst      {_total(burst, self.stacks)}")
            if sustained != burst:
                lines.append(f"{'':<8} sustained  {_total(sustained, self.stacks)}")
        mapped, plain = self.burst("read", page_mapped=True), self.burst("read")
        if self.value("mapping_lookup", "read") is not None:
            if mapped != plain:
                lines.append(f"* page-mapped reads (KV cache, HBF_LOGICAL) stop at {_rate(mapped.GBps)} GB/s; "
                             "static data (weights) needs no lookup")
            else:
                lines.append("* page-mapped data only (KV cache, HBF_LOGICAL); static data (weights) needs no lookup")
        burst = self.burst("read")
        thermal = self.engine["thermal"]
        if thermal is None:
            lines.append("heat     not modelled in this configuration, so these rates have no sustained "
                         "limit; hbf-thermal-enable=true adds it")
        elif self.sustained("read") == burst:
            lines.append(f"heat     does not bind reads: {_rate(self.value('thermal', 'read'))} GB/s could be sustained")
        else:
            lines.append(
                f"heat     a stack may dissipate {thermal['light_budget_w']:.3g} W of media power at "
                f"{thermal['throttle_c']:g} C behind {thermal['boundary_c']:g} C coolant and "
                f"{thermal['resistance_c_per_w']:g} C/W;")
            lines.append(
                f"{'':<8} sustaining {_rate(burst.GBps)} GB/s takes "
                f"{self.media_power_w(burst.GBps):.3g} W, so at most "
                f"{self.required_resistance_c_per_w(burst.GBps):.2f} C/W")
        return "\n".join(lines)

    def heading(self) -> str:
        engine = self.engine
        dies = int(engine["dies_per_stack"])
        return (
            " + ".join(self.configuration)
            + f"\n{self.stacks} HBF stacks of {self.raw_bytes_per_stack / 2**30:,.4g} GiB: "
            + f"{dies} dies x {int(engine['banks_per_stack']) // dies} banks, "
            + f"tR {engine['read_ns'] / 1000:g} us, tPROG {engine['program_ns'] / 1000:g} us, "
            + f"OCP grade {engine['speed_grade']}"
        )


def _rate(value: float | None) -> str:
    if value is None:
        return "-"
    return f"{value:,.0f}" if value >= 100 else f"{value:.3g}"


def _total(ceiling: Ceiling, stacks: int) -> str:
    return (f"{_rate(ceiling.GBps):>6} GB/s per stack, {_rate(ceiling.GBps * stacks):>6} GB/s for "
            f"{stacks} stack{'s' if stacks != 1 else ''}: {ceiling.label}")


def bandwidth_limits(system: str | Path = DEFAULT_SYSTEM, overlays: Sequence[str | Path] = (),
                     options: Mapping[str, Any] | None = None) -> BandwidthLimits:
    """Resolve a system (+ overlays + key overrides) and return its HBF ceilings."""

    with tempfile.TemporaryDirectory() as scratch:
        descriptor = describe(system, overlays, options, scratch=Path(scratch))
    engine = descriptor.get("hbf_limits")
    if engine is None:
        raise HbfsimError("the engine reports no HBF ceilings; rebuild it with `python3 -m hbfsim build`")
    names = [catalog.display_name("system", system)]
    names += [catalog.display_name("overlay", overlay) for overlay in overlays]
    names += [f"{str(key).removeprefix('--')}={value}" for key, value in (options or {}).items()]
    return BandwidthLimits(tuple(names), descriptor["values"], engine)
