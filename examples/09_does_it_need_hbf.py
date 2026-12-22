#!/usr/bin/env python3
"""Example 9 — does your own application need HBF?

`python3 -m hbfsim workload` answers that for the shipped workloads. This
script describes an application of its own, a question-answering service that
keeps the KV cache of its whole document library: a request loads the KV of
the documents it retrieves instead of computing it again. The library is
written once and read often, which is what flash is good at, so the question
is how large it has to be before HBF is the only package that serves it.

    python3 examples/09_does_it_need_hbf.py

The service is made up (its numbers are at the top of the file). To study
yours, state what one step holds, reads, writes and computes, and how long it
may take.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # run from a clone without installing

import hbfsim  # noqa: E402
from hbfsim.runner import prepare_output_directory  # noqa: E402
from workloads.serving import MODELS, DataGroup, Demand  # noqa: E402


MODEL = MODELS["llama-3.1-70b"]
DOCUMENT_TOKENS = 2048
RETRIEVED = 8            # documents per request
QUESTION_TOKENS = 200
ANSWERING = 8            # requests being answered at any time
REQUESTS_PER_SECOND = 5.0
FIRST_TOKEN_MS = 450.0


def library(documents: int) -> Demand:
    """One request against a library of ``documents`` documents."""

    weights = MODEL.params * 1.0  # one byte per weight
    document = DOCUMENT_TOKENS * MODEL.kv_values_per_token * 2.0  # two bytes per KV number
    return Demand(
        title=f"answers from {documents:,} documents",
        step="first token", unit="requests", units_per_step=1, phases=MODEL.layers,
        data=(
            # Read for every token of an answer, so it has to stay in HBM.
            DataGroup("KV of open answers", ANSWERING * RETRIEVED * document, mutable=True, pinned=True),
            DataGroup("weights", weights, read_bytes=weights),
            # Read through the FTL: documents are added and removed over time.
            DataGroup("document KV", documents * document, read_bytes=RETRIEVED * document, mutable=True),
        ),
        flops=MODEL.forward_flops(QUESTION_TOKENS, RETRIEVED * DOCUMENT_TOKENS),
        target_ms=FIRST_TOKEN_MS, target_source="this example",
        steps_per_second=REQUESTS_PER_SECOND,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=None, help="output directory")
    args = parser.parse_args()
    out = prepare_output_directory(args.out, "does-it-need-hbf")

    runs = {documents: hbfsim.run_workload(library(documents), out_dir=out / str(documents))
            for documents in (200, 1000, 3000)}
    print(hbfsim.format_table([{**run.row(), "workload": f"{documents:,} documents"}
                               for documents, run in runs.items()], metrics=(), left=2))
    print("\nThe largest library in full:\n")
    print(runs[3000].report())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
