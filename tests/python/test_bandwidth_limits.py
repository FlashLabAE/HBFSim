#!/usr/bin/env python3
"""HBF bandwidth ceilings and the published design points stay truthful.

The shipped stack, every overlay under ``configs/overlays/hbf/design-points``
and the former default must resolve to the stack their source describes and
must deliver the ceiling the report prints when simulated, both cool and
heat-soaked. The shipped cooling must follow from the HBM4 numbers it is
derived from.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import hbfsim  # noqa: E402
from hbfsim import catalog, cli, limits  # noqa: E402
from hbfsim_client import Transaction  # noqa: E402


DEFAULT, FORMER = "", "former-default-stack"
# overlay: (dies per stack, banks per die, GiB per stack, tR us, binding
#           resource, GB/s the source states, how far above it the array may land)
STACKS = {
    DEFAULT: (16, 64, 512, 4.0, "array", 1048.6, 1.001),
    "hbfcostsim": (16, 48, 512, 2.0, "interface", 1500.0, 1.03),
    "flint": (16, 32, 512, 2.0, "array", 1000.0, 1.05),
    "flashaccel": (8, 96, 192, 4.0, "array", 768.0, 1.03),
    FORMER: (16, 16, 512, 4.0, "array", 262.1, 1.001),
}
# The published profiles, full-size and miniquick: one stack, different capacities.
PROFILES = [profile.name for profile in catalog.profiles("system") if profile.name != "sglang-small"]
# Its 1 GB/s path out of each bank takes a little longer than the array.
NARROW = "server-hbm128-hbf512-tight-fabric"


def names(overlay: str) -> list[str]:
    return [overlay] if overlay else []


def read_rate(overlays: list[str], *, gib: int = 2) -> float:
    """Simulated GB/s per stack of one static sequential stream."""

    chunk = 1 << 20
    count = gib * 1024
    with tempfile.TemporaryDirectory() as directory:
        with hbfsim.open_session("4hbm-4hbf", overlays, out_dir=Path(directory) / "session",
                                 static_hbf_blocks_per_plane=8) as session:
            result = session.run([
                Transaction(id=f"r{index}", target="HBF_STATIC", op="R", addr=index * chunk,
                            bytes=chunk, issue_ns=0.0)
                for index in range(count)
            ], completions=False)
    return count * chunk / result.elapsed_ns / 4


class DesignPointTest(unittest.TestCase):
    def test_every_design_point_is_checked(self) -> None:
        shipped = {profile.path.stem for profile in catalog.profiles("overlay")
                   if profile.name.startswith("hbf/design-points/")}
        self.assertEqual(shipped, set(STACKS) - {DEFAULT, FORMER})

    def test_every_profile_ships_the_default_stack(self) -> None:
        reference = hbfsim.bandwidth_limits("4hbm-4hbf")
        for system in PROFILES:
            with self.subTest(system=system):
                report = hbfsim.bandwidth_limits(system)
                self.assertEqual(report.engine["banks_per_stack"], 1024)
                for direction in limits.DIRECTIONS:
                    self.assertEqual(report.sustained(direction), reference.sustained(direction))
                if system != NARROW:
                    self.assertEqual(report.burst("read"), reference.burst("read"))
                self.assertEqual(report.burst("read", page_mapped=True), report.burst("read"))

    def test_the_former_default_is_one_overlay_away(self) -> None:
        for system in PROFILES:
            with self.subTest(system=system):
                report = hbfsim.bandwidth_limits(system, [FORMER])
                self.assertEqual(report.engine["banks_per_stack"], 256)
                if system != NARROW:
                    self.assertAlmostEqual(report.burst("read").GBps, 262.144)
                # 18 W at 8 pJ/bit: that cooling never slowed that array.
                self.assertAlmostEqual(report.value("thermal", "read"), 281.25)
                self.assertEqual(report.sustained("read"), report.burst("read"))
                self.assertAlmostEqual(report.value("mapping_lookup", "read"), 819.2)

    def test_design_points_resolve_to_their_sources(self) -> None:
        for name, (dies, banks, gib, read_us, resource, rate, slack) in STACKS.items():
            with self.subTest(design=name):
                report = hbfsim.bandwidth_limits("4hbm-4hbf", names(name))
                self.assertEqual(report.engine["dies_per_stack"], dies)
                self.assertEqual(report.engine["banks_per_stack"], dies * banks)
                self.assertEqual(report.engine["read_ns"], read_us * 1000)
                self.assertAlmostEqual(report.raw_bytes_per_stack / 2**30 / gib, 1.0, delta=0.003)
                burst = report.burst("read")
                self.assertEqual(burst.resource, resource)
                self.assertGreaterEqual(burst.GBps, rate * 0.999)
                self.assertLessEqual(burst.GBps, rate * slack)
                # Page-mapped data must not stop at an undersized host.
                self.assertEqual(report.burst("read", page_mapped=True), burst)

    def test_design_points_deliver_their_ceilings(self) -> None:
        for name in STACKS:
            with self.subTest(design=name):
                report = hbfsim.bandwidth_limits("4hbm-4hbf", names(name))
                cool = read_rate(names(name))
                self.assertLessEqual(cool, report.burst("read").GBps * 1.0001)
                self.assertGreater(cool, report.burst("read").GBps * 0.95)
                hot = read_rate([*names(name), "thermal-steady-state-start"])
                self.assertEqual(report.sustained("read").resource, "array" if name == FORMER else "thermal")
                self.assertLess(hot, report.sustained("read").GBps * 1.02)
                self.assertGreater(hot, report.sustained("read").GBps * 0.95)


class LimitsReportTest(unittest.TestCase):
    def test_required_resistance_sustains_the_burst(self) -> None:
        design = ["hbfcostsim"]
        report = hbfsim.bandwidth_limits("4hbm-4hbf", design)
        self.assertEqual(report.sustained("read").resource, "thermal")
        needed = report.required_resistance_c_per_w(report.burst("read").GBps)
        cooled = hbfsim.bandwidth_limits(
            "4hbm-4hbf", design, {"hbf-thermal-resistance-c-per-w": needed * 0.999})
        self.assertEqual(cooled.sustained("read"), cooled.burst("read"))
        warmer = hbfsim.bandwidth_limits(
            "4hbm-4hbf", design, {"hbf-thermal-resistance-c-per-w": needed * 1.01})
        self.assertEqual(warmer.sustained("read").resource, "thermal")

    def test_page_mapped_reads_name_the_host_lookup_limit(self) -> None:
        report = hbfsim.bandwidth_limits("4hbm-4hbf", [FORMER], {"hbf-read-ns": 1000})
        self.assertEqual(report.burst("read").resource, "array")
        self.assertEqual(report.burst("read", page_mapped=True).resource, "mapping_lookup")
        self.assertIn("page-mapped reads (KV cache, HBF_LOGICAL) stop at 819 GB/s", report.summary())

    def test_no_thermal_model_means_no_sustained_claim(self) -> None:
        report = hbfsim.bandwidth_limits("4hbm-4hbf", options={"hbf-thermal-enable": False})
        self.assertEqual(report.sustained("read"), report.burst("read"))
        self.assertIsNone(report.media_power_w(100.0))
        self.assertIsNone(report.required_resistance_c_per_w(100.0))
        self.assertIn("not modelled", report.summary())

    def test_cooling_is_what_hbm4_needs(self) -> None:
        for system in PROFILES:
            with self.subTest(system=system):
                values = catalog.parse_config(catalog.resolve("system", system))
                resistance = float(values["hbm-thermal-resistance-c-per-w"])
                self.assertEqual(resistance, float(values["hbf-thermal-resistance-c-per-w"]))
                pins = int(values["hbm-channels"]) * int(values["hbm-channel-width-bits"])
                rated = pins * float(values["hbm-pin-rate-gbps"]) / 8 * float(values["hbm-bandwidth-efficiency"])
                power = (float(values["hbm-thermal-static-power-w"])
                         + rated * 8e-3 * float(values["hbm-thermal-read-energy-pj-per-bit"]))
                largest = (float(values["hbm-thermal-limit-c"]) - float(values["hbm-thermal-ambient-c"])) / power
                self.assertAlmostEqual(resistance, largest, delta=0.01)
                self.assertLessEqual(resistance, largest)

    def test_command_prints_the_same_numbers(self) -> None:
        report = hbfsim.bandwidth_limits("4hbm-4hbf", ["flint"])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(cli.main(["limits", "--overlay", "flint", "--format", "json"]), 0)
        self.assertEqual(json.loads(output.getvalue()), report.as_dict())
        for style in ("text", "markdown", "csv"):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(cli.main(["limits", "--overlay", "flint", "--format", style]), 0)
            self.assertIn("hbf-read-ns", output.getvalue())
        self.assertEqual(set(limits.RESOURCES) - {"credits", "mapping_lookup"},
                         set(report.engine["program"]))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--build-dir", type=Path, default=ROOT / "build")
    args, remaining = parser.parse_known_args()
    os.environ["HBFSIM_BUILD_DIR"] = str(args.build_dir.resolve())
    program = unittest.main(argv=[sys.argv[0], *remaining], exit=False)
    return 0 if program.result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
