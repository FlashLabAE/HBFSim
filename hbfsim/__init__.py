"""HBFSim front door: build, run, sweep and inspect simulations from Python.

Command line::

    python3 -m hbfsim quickstart

Python::

    import hbfsim

    result = hbfsim.run(system="4hbm-4hbf", scenarios="all-hbm,all-hbf")
    print(result.table())
    print(result.scenario("all-hbf")["p95_latency_us"])

    points = hbfsim.sweep(vary={"hbf-read-ns": [2000, 4000, 8000]},
                          scenarios="all-hbf")

    result = hbfsim.run_workload("moe-decode")
    print(result.report())

This package only orchestrates the compiled programs and reads their
receipts; the physical model lives in C++ (``src/``) and the low-level
transaction protocol in :mod:`hbfsim_client`.
"""

import sys

if sys.version_info < (3, 10):
    raise SystemExit(
        f"HBFSim requires Python 3.10 or newer; {sys.executable} is "
        f"Python {sys.version.split()[0]}."
    )

from hbfsim.catalog import (
    CORE_SCENARIOS,
    SCENARIOS,
    default_policy,
    profiles,
    resolve,
)
from hbfsim.limits import BandwidthLimits, bandwidth_limits
from hbfsim.results import (
    METRICS,
    RunResult,
    ScenarioResult,
    format_table,
    load_summary,
)
from hbfsim.session import open_fine_session, open_session
from hbfsim.runner import (
    RunSpec,
    SweepPoint,
    generate_demo_trace,
    run,
    sweep,
)
from hbfsim.workload import Offload, WorkloadResult, run_workload
from hbfsim.workspace import (
    HbfsimError,
    build,
    build_directory,
    doctor,
    find_executable,
    repository_root,
    require_executable,
)

__version__ = "0.1.0"

__all__ = [
    "BandwidthLimits",
    "CORE_SCENARIOS",
    "HbfsimError",
    "METRICS",
    "Offload",
    "RunResult",
    "RunSpec",
    "SCENARIOS",
    "ScenarioResult",
    "SweepPoint",
    "WorkloadResult",
    "bandwidth_limits",
    "build",
    "build_directory",
    "default_policy",
    "doctor",
    "find_executable",
    "format_table",
    "generate_demo_trace",
    "load_summary",
    "open_session",
    "open_fine_session",
    "profiles",
    "repository_root",
    "require_executable",
    "resolve",
    "run",
    "run_workload",
    "sweep",
]
