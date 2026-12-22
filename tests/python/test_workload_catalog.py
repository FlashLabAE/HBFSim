#!/usr/bin/env python3
"""The workload catalog stays true to its sources and its verdicts to the simulator.

Model shapes must reproduce the published parameter counts, placement and
flash-life arithmetic must hold on cases small enough to check by hand, and
every verdict must come out of a simulated run at least once. Simulated steps
are held against the ceilings ``hbfsim limits`` derives independently.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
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
from hbfsim import cli, workload  # noqa: E402
from workloads.serving import (  # noqa: E402
    MODELS, WORKLOADS, DataGroup, Demand, estimate, place, resolve,
)


# Published totals: all parameters and those active per token, in billions,
# and the bytes of KV cache per token in 16 bits.
PUBLISHED = {
    "deepseek-v3": (671, 37, 70_272),
    "qwen3-235b": (235, 22, 192_512),
    "llama-3.1-405b": (405, 405, 516_096),
    "llama-3.1-70b": (70.6, 70.6, 327_680),
    "llama-3.1-8b": (8.03, 8.03, 131_072),
}


def demand(*groups: DataGroup, **changes) -> Demand:
    fields = dict(title="test", step="step", unit="items", units_per_step=1, phases=4,
                  data=groups, flops=1e12, target_ms=100.0, target_source="test")
    return Demand(**{**fields, **changes})


class ModelTest(unittest.TestCase):
    def test_shapes_reproduce_published_sizes(self) -> None:
        self.assertEqual(set(MODELS), set(PUBLISHED))
        for name, (total, active, kv_bytes) in PUBLISHED.items():
            with self.subTest(name):
                shape = MODELS[name]
                self.assertAlmostEqual(shape.params / 1e9 / total, 1.0, delta=0.005)
                # Published active counts include the input embedding, which is only looked up.
                self.assertAlmostEqual(shape.active_params / 1e9 / active, 1.0, delta=0.07)
                self.assertEqual(shape.kv_values_per_token * 2, kv_bytes)

    def test_distinct_experts(self) -> None:
        shape = MODELS["deepseek-v3"]
        self.assertAlmostEqual(shape.distinct_experts(1), shape.experts_per_token)
        self.assertLess(shape.distinct_experts(16), 16 * shape.experts_per_token)
        self.assertAlmostEqual(shape.distinct_experts(10_000), shape.experts)


class PlacementTest(unittest.TestCase):
    def test_pinned_then_busiest_bytes_first(self) -> None:
        placement = place(demand(
            DataGroup("idle", 100.0),
            DataGroup("busy", 40.0, read_bytes=40.0),
            DataGroup("pinned", 10.0, mutable=True, pinned=True),
            DataGroup("written", 40.0, read_bytes=20.0, write_bytes=20.0, mutable=True),
        ), 70.0)
        # The tie between the two busy groups goes to the one that would write to flash.
        self.assertEqual(placement.hbm_share, {"pinned": 1.0, "written": 1.0, "busy": 0.5, "idle": 0.0})
        self.assertTrue(placement.fits)
        self.assertEqual(placement.tier_resident_bytes, 120.0)
        self.assertEqual((placement.tier_static_read_bytes, placement.tier_mutable_read_bytes), (20.0, 0.0))
        self.assertEqual(placement.hbm_read_bytes + placement.tier_read_bytes, 60.0)
        self.assertFalse(place(placement.demand, 9.0).fits)

    def test_rejects_contradictions(self) -> None:
        for arguments in ({"resident_bytes": -1.0}, {"resident_bytes": 1.0, "write_bytes": 1.0}):
            with self.assertRaises(ValueError):
                DataGroup("bad", **arguments)
        with self.assertRaises(ValueError):
            demand(DataGroup("same", 1.0), DataGroup("same", 1.0))


class LifetimeTest(unittest.TestCase):
    LOAD = dict(read_Bps=0.0, write_Bps=0.0, resident_bytes=0.0, raw_bytes=1e12, pages_per_block=256,
                endurance_cycles=1e5, read_disturb_limit=1e6, retention_hours=24.0, write_amplification=1.3)

    def test_each_cause(self) -> None:
        year = 365.25 * 86400
        for load, cause, programmed in (
            ({"write_Bps": 1e9}, "writes", 1.3e9),
            ({"read_Bps": 1e12}, "read disturb", 256e6),
            ({"resident_bytes": 8.64e11}, "retention", 1e7),
        ):
            with self.subTest(cause):
                life = estimate(**{**self.LOAD, **load})
                self.assertEqual(life.largest_cause, cause)
                self.assertAlmostEqual(life.years, 1e17 / programmed / year)
        self.assertEqual(estimate(**self.LOAD).years, float("inf"))


class CatalogTest(unittest.TestCase):
    def test_entries_are_documented_and_named_apart(self) -> None:
        for name, entry in WORKLOADS.items():
            with self.subTest(name):
                self.assertEqual(entry.name, name)
                self.assertTrue(entry.sources and entry.assumptions)
                self.assertTrue(all(source.url.startswith("https://") for source in entry.sources))
                self.assertFalse(set(entry.parameters) & set(workload.ASSUMPTIONS))
                self.assertGreater(entry.demand().resident_bytes, 0)

    def test_parameters_convert_and_reject(self) -> None:
        known = WORKLOADS["moe-decode"].parameters
        self.assertEqual(resolve(known, {"input-tokens": "1e3"})["input_tokens"], 1000)
        for bad in ({"batch": "2.5"}, {"batch": -1}, {"target_ms": "soon"}, {"nope": 1}):
            with self.subTest(bad), self.assertRaises(ValueError):
                resolve(known, bad)


class VerdictTest(unittest.TestCase):
    # Every verdict, from the shipped workloads and from changes a study would make.
    CASES = {
        "needs-hbf": ("moe-decode", {}, {}),
        "offload-suffices": ("paused-sessions", {}, {}),
        "fits-hbm": ("small-chat", {}, {}),
        "wears-out": ("chat-kv-pool", {}, {}),
        "too-slow": ("dense-decode", {}, {"overlays": ("former-default-stack",)}),
        "too-big": ("model-switch", {"models": 40}, {}),
    }

    @classmethod
    def setUpClass(cls) -> None:
        cls.directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)

        def run(verdict: str) -> hbfsim.WorkloadResult:
            name, parameters, settings = cls.CASES[verdict]
            return hbfsim.run_workload(name, parameters, out_dir=Path(cls.directory.name) / verdict, **settings)

        with ThreadPoolExecutor(max_workers=3) as pool:
            cls.results = dict(zip(cls.CASES, pool.map(run, cls.CASES)))

    def test_every_verdict_is_reachable(self) -> None:
        self.assertEqual(set(self.CASES), set(workload.VERDICTS))
        for verdict, result in self.results.items():
            with self.subTest(verdict):
                self.assertEqual(result.verdict, verdict, result.report())

    def test_steps_match_the_ceilings(self) -> None:
        """No step beats the resource it waits for, and none is far behind it."""

        moe = self.results["needs-hbf"]
        per_step = moe.hbf.placement.tier_read_bytes / moe.limits.stacks / 1e6
        dense = self.results["too-slow"]
        offload = moe.offloads[0]
        for label, step_ms, bound_ms in (
            ("heat", moe.hbf.step_ms, per_step / moe.limits.sustained("read").GBps),
            ("array", moe.hbf_cool.step_ms, per_step / moe.limits.burst("read").GBps),
            ("former array", dense.hbf.step_ms, dense.hbf.placement.tier_read_bytes / dense.limits.stacks / 1e6
             / dense.limits.burst("read").GBps),
            ("host memory", offload.step_ms, offload.placement.tier_read_bytes / 600e6),
        ):
            with self.subTest(label):
                self.assertGreater(step_ms, 0.999 * bound_ms)
                self.assertLess(step_ms, 1.1 * bound_ms)
        self.assertEqual(moe.bottleneck, "heat")

    def test_reports(self) -> None:
        for verdict, result in self.results.items():
            with self.subTest(verdict):
                self.assertIn(workload.VERDICTS[verdict], result.report())
                saved = json.loads((result.out_dir / "result.json").read_text(encoding="utf-8"))
                self.assertEqual(saved, json.loads(json.dumps(result.as_dict())))
        self.assertIn("NAND array stops at 262", self.results["too-slow"].report())
        self.assertAlmostEqual(self.results["needs-hbf"].break_even_per_second,
                               self.results["needs-hbf"].hbf.units_per_second_per_package)


class InterfaceTest(unittest.TestCase):
    def test_custom_demand(self) -> None:
        """An application outside the catalog: 4 GB of every step come from 1 TB of tables."""

        with tempfile.TemporaryDirectory() as directory:
            result = hbfsim.run_workload(
                demand(DataGroup("tables", 1e12, read_bytes=4e9)), {"service_years": 1},
                offloads=[hbfsim.Offload("SSD", ("nvme-ssd",))], out_dir=Path(directory) / "run")
        self.assertEqual((result.name, result.verdict), ("custom", "needs-hbf"))
        self.assertEqual([setup.label for setup in result.offloads], ["SSD"])

    def test_command_line(self) -> None:
        def call(*arguments: str) -> tuple[int, str]:
            output = io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                return cli.main(["workload", *arguments]), output.getvalue()

        with tempfile.TemporaryDirectory() as directory:
            status, text = call("small-chat", "--vary", "batch=1,8", "--format", "json", "--out", f"{directory}/a")
            self.assertEqual(status, 0, text)
            self.assertEqual([run["parameters"]["batch"] for run in json.loads(text)], [1, 8])
            for arguments, message in (
                (("nope",), "unknown workload"),
                (("small-chat", "--param", "nope=1", "--out", f"{directory}/b"), "unknown parameter"),
                (("small-chat", "--set", "external-backing-media-read-bw=1", "--out", f"{directory}/c"),
                 "offload tier"),
            ):
                status, text = call(*arguments)
                self.assertEqual(status, 2)
                self.assertIn(message, text)
        status, text = call("all", "--explain")
        self.assertEqual(status, 0)
        for name in WORKLOADS:
            self.assertIn(f"{name}: ", text)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--build-dir", type=Path, default=ROOT / "build")
    args, remaining = parser.parse_known_args()
    os.environ["HBFSIM_BUILD_DIR"] = str(args.build_dir.resolve())
    program = unittest.main(argv=[sys.argv[0], *remaining], exit=False)
    return 0 if program.result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
