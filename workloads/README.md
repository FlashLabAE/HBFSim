# Workload catalog

> Status: Current
> Last reviewed: 2026-12-22

Workload code states what an application asks of memory, either as the demand
of one step at real size (`serving/`) or as a trace of accesses. It never
changes physical timing or picks a result: the simulator decides what the
accesses cost.

| Module | Responsibility |
| --- | --- |
| `serving/catalog.py` | The workloads of `python3 -m hbfsim workload`: parameters, sources, assumptions, and the demand they add up to |
| `serving/models.py` | Published model shapes, and the weights, KV cache and compute they imply |
| `serving/demand.py` | `Demand`, what one step holds, reads, writes and computes; `place`, which part of it goes to HBM |
| `serving/lifetime.py` | How long the flash lasts under writes, read disturb and retention |
| `synthetic/generate.py` | Deterministic sequential, random, strided and hotspot traces with explicit read/write mixes and semantic labels |
| `trace_analysis.py` | Spans, locality, reuse distance and size distributions of any trace, including TiB-scale span traces counted by interval |
| `quality.py` | Fail-closed qualification of a trace against declared footprint, span-inflation, reuse and working-set expectations |

## Serving workloads

`python3 -m hbfsim workload NAME` runs a catalog entry and says whether it
needs HBF; [Does a workload need HBF?](../docs/guides/hbf-workloads.md) explains
how. To add an entry, write a function in `serving/catalog.py` that turns its
parameters into a `Demand` and register it in `WORKLOADS` with the source of
every number that has one; numbers without a source are listed as assumptions.
Entries that HBF does not help are welcome.

## Traces

```bash
python3 workloads/synthetic/generate.py --output out/hot.trace --pattern hotspot \
  --pages 700 --ops 20000 --read-percent 0 --hot-page-percent 10 --hot-access-percent 90 --seed 1
python3 workloads/trace_analysis.py out/hot.trace
python3 -m hbfsim run --system 4hbm-4hbf --policy none --overlay endurance-regime-scaled \
  --trace out/hot.trace --scenarios all-hbf
```

The trace format is documented in [Extending HBFSim](../docs/guides/extending.md#2-workloads)
and the [workload replay guide](../docs/guides/workload-replay.md); the
[design-space recipes](../docs/guides/design-space.md) show which workload
fits which question. LLM-serving traffic over time, with continuous batching and
paged KV caches, comes from [ServeLoop](../docs/guides/serveloop.md), which
drives the engine directly instead of writing a trace.
