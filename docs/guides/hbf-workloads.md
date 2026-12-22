# Does a workload need HBF?

> Status: Current
> Last reviewed: 2026-12-22

HBF only earns its place when a workload is too big for HBM, too fast for host
memory or an SSD, and gentle enough on flash. `python3 -m hbfsim workload`
checks all three for one step of a workload at real model size: one decode
iteration, one first token, one resumed session. It takes a few seconds.

```bash
python3 -m hbfsim workload dense-decode
```

```text
dense-decode: llama-3.1-405b decode, 32 sequences of 10,080 tokens
HBF package: 4hbm-4hbf

data        size  read per decode iteration  written  in HBM
--------  ------  -------------------------  -------  ------
KV cache  166 GB                     161 GB  16.5 MB    100%
weights   406 GB                     406 GB        -      4%

overflow in                   read from it     step  fast enough  holds it  tokens/s/package
----------------------------  ------------  -------  -----------  --------  ----------------
HBF, throttled by heat              391 GB   148 ms          yes       yes             215.7
HBF, before it heats up             391 GB    94 ms          yes       yes             340.4
host LPDDR5X over NVLink-C2C        201 GB   335 ms           no       yes              95.4
host DRAM over PCIe 5               201 GB   3.74 s           no       yes              8.55
one NVMe SSD                        201 GB   14.4 s           no       yes             2.225
all HBM, 2 packages                      -  18.5 ms          yes       yes             862.6
target: 175 ms per decode iteration (MLPerf Inference v5.0, Llama 3.1 405B server: 99th percentile TPOT)

verdict: needs HBF: no other single package serves it
  - HBF needs 148 ms per decode iteration against a target of 175 ms, limited by heat
  - the flash lasts 10.3 years at this load, worn mostly by read disturb (needed: 5)
  - all-HBM takes 2 packages to hold 572 GB at 371 GB each
  - host LPDDR5X over NVLink-C2C: 1.9x too slow
  - host DRAM over PCIe 5: 21.4x too slow
  - one NVMe SSD: 82.2x too slow
  - HBF takes fewer packages than all-HBM up to 216 tokens/s; above that, HBM bandwidth pays off
```

## How the verdict is reached

Every package has eight memory slots. The HBF package fills four with HBM and
four with HBF; the alternatives fill all eight with HBM and send the overflow
to host memory or an SSD, or use as many all-HBM packages as it takes. Pinned
data and then the most-read bytes go to HBM. The engine then runs the first
three layers of the step at full size, with their HBM traffic and compute
alongside, and the later two stand for all of them.

| Verdict | Meaning |
| --- | --- |
| `too-big` | the data does not fit the HBF package |
| `too-slow` | the step misses its target on HBF; the report says what the stack would need |
| `wears-out` | the flash would not last its service life |
| `fits-hbm` | one all-HBM package holds everything |
| `offload-suffices` | eight HBM stacks plus an offload tier hold it and meet the target |
| `needs-hbf` | none of the above: HBF is the only single package that serves it |

The checks run in that order. HBF is judged at the temperature the load drives
it to: a stack that gets more heat than it can shed runs throttled, whatever
it could do cold.

## The catalog

```bash
python3 -m hbfsim workload all
```

| Workload | Step | Verdict | Target | HBF | Best offload that holds it | All-HBM packages | Flash life |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |
| `moe-decode` | DeepSeek-V3, 16 sequences | `needs-hbf` | 80 ms | 74.7 ms | 203 ms | 2 | 10 years |
| `dense-decode` | Llama 3.1 405B, 32 sequences | `needs-hbf` | 175 ms | 148 ms | 335 ms | 2 | 10 years |
| `long-context` | Qwen3-235B, 16 queries over shared million-token contexts | `needs-hbf` | 200 ms | 136 ms | 280 ms | 3 | 10 years |
| `model-switch` | first token from one of 20 idle 70B models | `needs-hbf` | 2 s | 16 ms | 3.7 s | 4 | 400 years |
| `paused-sessions` | four 33K-token sessions resume | `offload-suffices` | 450 ms | 44 ms | 48 ms | 3 | 14 years |
| `chat-kv-pool` | every prompt's KV written to a prefix cache | `wears-out` | 2 s | 117 ms | 369 ms | 5 | 0.8 years |
| `small-chat` | Llama 3.1 8B, 128 sequences | `fits-hbm` | 100 ms | 5.7 ms | - | 1 | - |

Model shapes come from the published configuration files, request lengths and
latency targets from MLPerf Inference, published traces and papers.
`workload NAME --explain` lists the source of each number, what is assumed,
and every parameter. The last three entries are there on purpose: a tool that
always answers "HBF" answers nothing.

Vary a parameter to find where the answer changes:

```bash
python3 -m hbfsim workload moe-decode --vary batch=4,5,6,8,16,17,18,32
python3 -m hbfsim workload paused-sessions --vary turn-gap-s=2,30,40,45,90
python3 -m hbfsim workload moe-decode --vary read-disturb-limit=1e5,1e6 --vary endurance-cycles=1e4,3e4,1e5
```

- **The useful range can be narrow.** DeepSeek-V3 needs HBF between 6 and 17
  sequences. Host LPDDR5X keeps up below that, and above it the experts one
  iteration touches take the stacks longer than 80 ms.
- **HBF saves packages, not time.** All-HBM is eight to twelve times faster in
  the decode workloads, but takes two or three packages just to hold the data.
  HBF needs fewer up to a demand of 215 to 235 tokens per second here.
- **Pauses have to be long.** Sessions that wait 2 s for a tool fit in HBM,
  and LPDDR5X holds those that wait 40 s. HBF is needed from about 45 s.
- **Reads wear flash too.** Streaming weights writes nothing, yet blocks have
  to be rewritten after so many reads. With 1e5 cycles and a rewrite every
  1e6 reads `moe-decode` lasts ten years; at 1e5 reads it lasts one. Blocks of
  1024 pages instead of 256 cost four times the wear, which turns
  `dense-decode` on the `hbfcostsim` and `flint` stacks into `wears-out`.

## Change the hardware

The HBF package is the `4hbm-4hbf` profile
([its stack and cooling](../../configs/README.md#stack-design-points)).
`--overlay` and `--set` change it, and `--vary` accepts config keys, `system` and
`overlay` as well as workload parameters:

```bash
python3 -m hbfsim workload dense-decode --overlay former-default-stack  # a quarter of the banks: too slow
python3 -m hbfsim workload dense-decode --vary overlay=flint,hbfcostsim,flashaccel
python3 -m hbfsim workload all --vary system=2hbm-6hbf,4hbm-4hbf,6hbm-2hbf
python3 -m hbfsim workload moe-decode --against on-package-lpddr  # add an alternative
```

`python3 -m hbfsim limits` shows what bounds a stack before anything is
simulated ([recipe](design-space.md#what-bounds-an-hbf-stack)).

## Your own application

State what one step holds, reads, writes and computes, and how long it may
take:

```python
import hbfsim
from workloads.serving import DataGroup, Demand

tables = Demand(
    title="feature store", step="query batch", unit="queries", units_per_step=64, phases=1,
    data=(DataGroup("tables", 1.5e12, read_bytes=6e9),
          DataGroup("updates", 2e10, read_bytes=1e8, write_bytes=1e6, mutable=True)),
    flops=2e13, target_ms=20.0, target_source="our service", steps_per_second=20)
print(hbfsim.run_workload(tables).report())
```

`mutable` data sits behind the flash translation layer, `pinned` data must stay
in HBM, and leaving out `steps_per_second` runs steps back to back.
[Example 9](../../examples/09_does_it_need_hbf.py) does this for a document
library and finds the size at which it starts to need HBF.

## What the numbers assume

- **Compute and flash limits** are parameters: 8.75 PFLOPS sustained, 10% of
  HBM kept free, five years of service, 1e5 program/erase cycles, a rewrite
  after 1e6 reads of a block and after 24 hours, and a write amplification of
  1.3. No product publishes the flash limits. Change them with `--param`.
- **One step at a time.** Steps do not queue behind or disturb each other.
- **Placement is fixed and knows the traffic.** For caching and eviction under
  a changing load, use [ServeLoop](serveloop.md) or a
  [Python policy](extending.md#3-policies-in-python).
- **Transfers are large and sequential.** An application that reads small
  scattered records needs a [trace](workload-replay.md), because flash senses
  whole pages.
- **Flash life is arithmetic, not simulation.** The load is taken to run around
  the clock with wear spread evenly over the device, and the rewrites are not
  added to the step time.
- **All-HBM packages exchange data for free**, which favors them.
- **Cost, power and package area are not compared.**

Three layers are enough: running nine moved no result of `moe-decode`,
`dense-decode`, `long-context` or `paused-sessions` by more than 0.2%.
