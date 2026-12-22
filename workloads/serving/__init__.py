"""LLM-serving workloads at real model size, and what they ask of memory.

``models`` holds published model shapes, ``catalog`` the named workloads,
``demand`` the hardware-independent description of one step and its placement,
and ``lifetime`` the flash wear it causes. Nothing here runs the simulator;
:mod:`hbfsim.workload` does.
"""

from workloads.serving.catalog import WORKLOADS, Parameter, Source, Workload, resolve
from workloads.serving.demand import DataGroup, Demand, Placement, place
from workloads.serving.lifetime import Lifetime, estimate
from workloads.serving.models import MODELS, ModelShape

__all__ = [
    "MODELS",
    "WORKLOADS",
    "DataGroup",
    "Demand",
    "Lifetime",
    "ModelShape",
    "Parameter",
    "Placement",
    "Source",
    "Workload",
    "estimate",
    "place",
    "resolve",
]
