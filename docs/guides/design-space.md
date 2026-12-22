# Design-space recipes

> Status: Current
> Last reviewed: 2026-12-22

Each recipe below is a common HBF design question with commands that were run
against this revision. Result tables are examples from the shipped profiles;
the point of a recipe is the method, and your numbers will move with the
workload and parameters. Commands run from the repository root after
`python3 -m hbfsim build`.

## Before you start: match the workload to the question

The built-in smoke trace (`--demo-tokens 4 --demo-layers 2`, 1,920 accesses;
`16`/`8` gives about 55,000) finishes in a second but moves 0.1 MB (3.5 MB).
It exposes **latency, FTL and write-path** effects well. It does **not**
stress capacity, link bandwidth or thermal limits:

| Question depends on… | Use |
| --- | --- |
| whether HBF pays off at all | the [workload catalog](hbf-workloads.md): one step at real model size |
| what a stack can deliver at best | [`limits`](#what-bounds-an-hbf-stack), which simulates nothing |
| latency, mapping, write buffering, WAF | the smoke trace, possibly larger (`--demo-tokens 16 --demo-layers 8`) |
| sustained bandwidth | a burst through the engine ([example 3](../../examples/03_read_bandwidth_ceiling.py)) or a long trace |
| GC, wear and lifetime | a write-heavy trace on a small HBF (recipe below) |
| capacity and HBM:HBF ratio | the workload catalog, or a serving run through [ServeLoop](serveloop.md) |
| thermal throttling | a steady-state start (`thermal-steady-state-start`) or sustained load over seconds; see [Thermal limits](#thermal-limits) |

Two habits keep sweeps honest: compare points that replay the **same trace**
(`sweep` does this for you), and read every **warning** — an open-loop arrival
rate above a device's peak turns latency into queueing time. Add
`--set max-outstanding-requests=64` for closed-loop admission when latency is
the claim.

## How far is HBF from HBM, and which placement closes the gap?

```bash
python3 -m hbfsim quickstart
```

On the smoke trace, `all-hbf` is three orders of magnitude slower than
`all-hbm`; `flat`, `direct-read` and `hbf-streaming` land in between depending
on which data they keep in flash. Change the placement boundary with
`--set flat-hbm-bytes=...` or the layer buffer with
`--set layer-buffer-bytes=...` and rerun. [Example 1](../../examples/01_first_comparison.py)
shows how to read individual numbers out of the result. All of this fits in HBM;
the quick start ends with a workload that does not.

## What bounds an HBF stack?

```bash
python3 -m hbfsim limits
```

```text
4hbm-4hbf
4 HBF stacks of 512 GiB: 16 dies x 64 banks, tR 4 us, tPROG 75 us, OCP grade 2

GB/s per stack       read  program  set by
-----------------  ------  -------  ------
NAND array          1,049     50.6  hbf-dies-per-channel, hbf-planes-per-die, hbf-read-ns, hbf-program-ns
Die command issue  26,214   26,214  hbf-flash-tsu-issue-ns
ECC engines         6,144    6,144  hbf-ecc-decode-raw-bw, hbf-ecc-encode-raw-bw
Raw channels        1,536    1,536  hbf-channel-bw
TSVs                1,536    1,536  hbf-tsv-bw
Base-die SRAM       2,048    2,048  hbf-logic-sram-bw
UCIe interface      1,536    1,536  hbf-speed-grade, hbf-channels
Page-read credits   3,852        -  hbf-page-read-queue-depth-per-stack
L2P lookups *       4,096        -  hbf-mapping-compute-workers, hbf-ctrl-dram-issue-ns
Heat, once hot        663       32  hbf-thermal-resistance-c-per-w, hbf-thermal-read-energy-pj-per-bit

read     burst       1,049 GB/s per stack,  4,194 GB/s for 4 stacks: NAND array
         sustained     663 GB/s per stack,  2,653 GB/s for 4 stacks: heat
program  burst        50.6 GB/s per stack,    203 GB/s for 4 stacks: NAND array
         sustained      32 GB/s per stack,    128 GB/s for 4 stacks: heat
* page-mapped data only (KV cache, HBF_LOGICAL); static data (weights) needs no lookup
heat     a stack may dissipate 42.4 W of media power at 85 C behind 45 C coolant and 0.9 C/W;
         sustaining 1,049 GB/s takes 67.1 W, so at most 0.58 C/W
```

Each row is what one resource could carry if every other one were free, so the
smallest is a ceiling that no steady stream passes. Look here before a sweep:
only the keys of the binding row can move the result. The default stack is bound
by its array while it is cool, and by heat after about a quarter of a second at
full rate. A shorter page read lets it fill its interface but does not move the
sustained rate:

```bash
python3 -m hbfsim limits --set hbf-read-ns=2700
```

```text
read     burst       1,536 GB/s per stack,  6,144 GB/s for 4 stacks: UCIe interface
         sustained     663 GB/s per stack,  2,653 GB/s for 4 stacks: heat
heat     a stack may dissipate 42.4 W of media power at 85 C behind 45 C coolant and 0.9 C/W;
         sustaining 1,536 GB/s takes 98.3 W, so at most 0.40 C/W
```

The [stack design points](../../configs/README.md#stack-design-points) are
published geometries ready to use as overlays. `former-default-stack` is the
stack the profiles had before December 2026: 262 GB/s, bound by its array.

## Interface speed grade or NAND sensing: what limits read bandwidth?

```bash
python3 examples/03_read_bandwidth_ceiling.py
```

```text
grade                   tR=4us                  tR=2us                  tR=1us
1       1,491 (UCIe interface)  1,508 (UCIe interface)  1,517 (UCIe interface)
2           3,887 (NAND array)  5,331 (UCIe interface)  5,334 (UCIe interface)
3           3,892 (NAND array)    5,444 (Raw channels)    5,458 (Raw channels)
```

These are GB/s over four stacks. A burst this short spends part of its time
filling and draining them; one twelve times as long (`--pages 786432`) comes
within 3% of each ceiling. Grade 1 is bound by its interface at any tR. Grade 2
is bound by the array at 4 us and by its interface at 2 us. Grade 3 adds next to
nothing: at 4 us the array binds, and below that the raw channels and TSVs,
which stay at their grade-2 rates. The runner says so
directly — `run --overlay ocp-v070-grade3` warns that the raw channel and TSV
ceilings are below the interface bandwidth. Raise `hbf-channel-bw` and
`hbf-tsv-bw` together with a shorter `hbf-read-ns` to find the next bottleneck.

## What does the FTL mapping strategy cost?

```bash
python3 -m hbfsim sweep --overlay cached-l2p-1-over-1000 \
  --vary overlay=mapping/page-cache,mapping/entry-cache,mapping/compressed-cache,mapping/block \
  --scenarios all-hbf --demo-tokens 16 --demo-layers 8 --jobs 4 \
  --metrics makespan_us,mean_latency_us,p95_latency_us,hbf_waf,hbf_block_erases
```

```text
overlay                   scenario  makespan (us)  mean lat (us)  p95 lat (us)  HBF WAF  erases
mapping/page-cache        all-hbf           5,441          63.12           594    1.792     172
mapping/entry-cache       all-hbf          10,480          37.61          44.8    1.792     172
mapping/compressed-cache  all-hbf           5,701          65.03         557.9    1.792     172
mapping/block             all-hbf          22,469          533.4         2,161    14.48      13
```

`cached-l2p-1-over-1000` gives the mapping cache an HBM budget of 1/1000 of HBF
capacity; the swept overlay then selects what the cache holds. Entry caching
trades makespan for much better request latency here; block mapping needs a
tiny table but rewrites whole blocks on small updates (8× the WAF). The fully
resident page table (`mapping/resident`) does not fit this budget, and the
sweep reports that point as rejected. Vary the budget with
`--set hbf-ctrl-dram-capacity-denominator=...`. The
[mapping organizations reference](../reference/hbf-mapping-organizations.md)
describes every strategy; [example 2](../../examples/02_ftl_mapping_tradeoffs.py)
is the same study as a script.

## Does NAND program time matter?

```bash
python3 -m hbfsim sweep --vary hbf-program-ns=37500,75000,150000 \
  --scenarios all-hbf --demo-tokens 16 --demo-layers 8 --jobs 3 \
  --metrics makespan_us,mean_latency_us,p95_latency_us
```

```text
hbf-program-ns  scenario  makespan (us)  mean lat (us)  p95 lat (us)
37500           all-hbf           4,850          24.84         80.89
75000           all-hbf           4,925          24.84         80.89
150000          all-hbf           5,075          24.84         80.89
```

Request latency does not change: the host write buffer acknowledges writes and
programs flash in the background, so tPROG only lengthens the drain at the end
(makespan). Program time reaches the critical path once writes outrun the
buffer — shrink `hbf-write-buffer-pages` or use a write-heavy trace to find
that point.

## Wear leveling versus write amplification

GC and wear need writes that fill the device. Generate a hotspot write stream
and replay it on a scaled-down HBF (`endurance-regime-scaled`: 4 MiB raw, so
GC runs within seconds):

```bash
mkdir -p out
python3 workloads/synthetic/generate.py --output out/hot-writes.trace \
  --pattern hotspot --pages 700 --ops 20000 --read-percent 0 \
  --hot-page-percent 10 --hot-access-percent 90 --seed 1
python3 -m hbfsim sweep --system 4hbm-4hbf --policy none \
  --overlay endurance-regime-scaled --trace out/hot-writes.trace \
  --vary hbf-gc-wear-leveling-weight=0,0.5 --scenarios all-hbf --jobs 2 \
  --metrics makespan_us,hbf_waf,hbf_block_erases,hbf_max_block_erases,hbf_gc_relocations
```

```text
hbf-gc-wear-leveling-weight  scenario  makespan (us)  HBF WAF  erases  max P/E  GC copies
0                            all-hbf       1.738e+06    1.006   2,518      106        120
0.5                          all-hbf       2.359e+06    1.124   2,815       46      2,484
```

Without wear leveling, GC keeps recycling the hot blocks: the most-worn block
reaches 106 erases while writes stay nearly unamplified. Weight 0.5 moves cold
data out of fresh blocks, cutting the worst block to 46 erases — about 2.3×
more lifetime — for 12% write amplification and a 36% longer run. Each run
directory's `summary-hbf-wear/all-hbf.html` maps the per-block wear. Lifetime
projection and zone management are covered by the
[host HBF management reference](../reference/host-hbf-management.md).

## Is HBF a better capacity tier than DRAM, CXL or SSDs?

```bash
python3 examples/06_capacity_tier_media.py
```

The backing overlays (`host-dram`, `cxl-memory`, `on-package-lpddr`,
`nvme-ssd`, `cxl-ssd`, plus `cxl-ssd-cached` for a device DRAM cache) swap the
device behind HBM, and `external-streaming` streams layers from it exactly as
`hbf-streaming` does from HBF. Most envelopes are exploratory; the
`backing/calibrated/` overlays carry measured A100/H200 host timings. Heed the
open-loop warnings, or add `--set max-outstanding-requests=64`.

That example compares devices on a small stream. Whether an application needs
HBF rather than one of them depends on its size and deadline:
`python3 -m hbfsim workload NAME` compares both, and `--against OVERLAY` adds a
backing device to the comparison.

## How much HBM versus how much HBF?

The topology profiles `2hbm-6hbf`, `4hbm-4hbf`, `6hbm-2hbf` and
`eight-stack-baseline` keep eight stack slots and vary the split (the
`miniquick/` variants are capacity-scaled). A ratio question is a capacity
question, so it needs a workload whose footprint approaches HBM: model
weights plus KV cache for a real model and batch. On the smoke trace every
topology fits in HBM and the results barely differ.

```bash
python3 -m hbfsim workload moe-decode dense-decode long-context --vary system=2hbm-6hbf,4hbm-4hbf,6hbm-2hbf
```

```text
workload      system     verdict    target_ms  hbf_ms  best_offload_ms  all_hbm_packages  flash_years
------------  ---------  ---------  ---------  ------  ---------------  ----------------  -----------
moe-decode    2hbm-6hbf  needs-hbf         80   59.56            202.6                 2        10.28
moe-decode    4hbm-4hbf  needs-hbf         80   74.72            202.6                 2        10.23
moe-decode    6hbm-2hbf  too-slow          80   120.6            202.6                 2        10.16
dense-decode  2hbm-6hbf  too-big          175   122.3            335.4                 2        9.483
dense-decode  4hbm-4hbf  needs-hbf        175   148.3            335.4                 2        10.26
dense-decode  6hbm-2hbf  too-slow         175   224.1            335.4                 2        10.19
long-context  2hbm-6hbf  needs-hbf        200   114.4            280.3                 3        10.21
long-context  4hbm-4hbf  needs-hbf        200   135.6            280.3                 3        10.17
long-context  6hbm-2hbf  needs-hbf        200     199            280.3                 3        10.04
```

HBF stacks add read bandwidth, so more of them shorten the step, until the KV
cache of `dense-decode` no longer fits two HBM stacks. [Does a workload need
HBF?](hbf-workloads.md) explains the columns. For batching and placement over
time, run [ServeLoop](serveloop.md) with `--system configs/systems/<topology>.cfg`.

## Thermal limits

HBF follows the four thermal modes of OCP HBF v0.7.0 section 9.2. Each stack
has a lumped RC node for its junction temperature; reads, programs and erases
deposit energy and the node cools toward the package boundary. At LTT
(`hbf-thermal-throttle-c`, 85 C in the shipped profiles) the firmware enters
**light throttling** and paces media operations to a power budget
(`hbf-thermal-throttle-power-w`; `0` derives the budget that holds the node
at LTT, 42.4 W per stack at the 45 C boundary, 14.7 W at 70 C). If the node still
reaches STT (`hbf-thermal-severe-c`, 95 C) the stack enters **severe
throttling**: it asserts CATTRIP and accepts no command until it has cooled
below LTT. At `hbf-thermal-shutdown-c` (105 C) the run fails closed. The
[model reference](../reference/model.md#thermal-reliability-and-evidence-limits)
has the entry and exit rules.

The thermal time constant is 0.27 s in the shipped profiles (R × C), so a
millisecond trace never heats a stack from cold while a second of traffic
brings it to its steady state. Two overlays make the modes
observable: `thermal-steady-state-start` boots every stack at LTT with
pacing active (the steady state of a stack that has been serving for a
while), and `thermal-boundary-55c`/`65c`/`70c` raise the package boundary,
which shrinks the sustainable budget. `package-coupling-liquid-cooled`
replaces the fixed boundary with a package network (it replaces the
`thermal-boundary` overlays rather than adding to them): a 700 W GPU and the
HBM stacks (each HBM stack is its own thermal node fed by the bytes it
serves) heat the HBF stacks through lid and interposer conductances, so the
boundary becomes a result of the workload, and the network boots at its idle
steady state; `package-cascaded-hbf` on top of it hangs
every HBF stack behind an HBM base die, whose PHY then carries the HBF bytes.
Under that network Tiered placements, which write every HBF byte into HBM and
read it back, heat the HBM stacks and through them the HBF boundary more than
Peer placements that read HBF directly. Example 7 issues one read burst under
the thermal model off, light throttling at a 70 C boundary, and a 44 W
budget that boundary cannot carry (with a compressed thermal mass so the
heat-up fits the burst):

```bash
python3 examples/07_thermal_throttling.py
```

```text
               run      budget W          GB/s   paced reads  halted reads       CATTRIP        peak C      light us     severe us
       thermal off             -        3886.6             0             0             0             -           0.0           0.0
  light throttling          14.7         898.5        65,536             0             0          85.0        1171.7           0.0
 severe throttling          44.0        1230.2        65,536        62,624            88          95.0         399.6         446.7
```

Light throttling caps the burst at the budget divided by the energy per bit
(14.7 W ÷ 64 pJ/B ≈ 229 GB/s per stack, 4.3× below the unthrottled burst). The
44 W budget runs faster but the stacks heat to STT every few microseconds of
compressed time, CATTRIP goes high 88 times, and the stacks spend 447 µs
halted against 400 µs throttled: a budget the cooling cannot carry is a
fault condition, not a performance setting. The same telemetry is in every
summary and session receipt:

```bash
python3 -m hbfsim run --system 2hbm-6hbf --overlay thermal-steady-state-start \
  --scenarios all-hbf \
  --metrics makespan_us,hbf_peak_temperature_c,hbf_thermal_paced_ops,hbf_thermal_halted_ops,hbf_cattrip_assertions
```

`hbf_stats.thermal_*` in `summary.json` carries paced and halted operations,
light and severe entries, the time in each mode, media energy and the peak
and final temperatures; a session's `device_delta.hbf` reports the same
counters per batch and `final_device_totals["hbf"]["state"]` the end state.
The energy and RC values are derived from published measurements and stack
geometry, the boundary and thresholds are study choices, and none is an HBF
product measurement: [HBF thermal parameters](../reference/thermal-parameters.md)
gives each derivation and its range, so compare mechanisms and
sensitivities, not absolute temperatures.

## Your own idea

A policy that decides what to keep in HBM is a Python function over
transactions: [example 5](../../examples/05_custom_policy.py) prototypes a
promotion cache in about sixty lines. [Extending HBFSim](extending.md)
explains the next steps, and the "Share a study, result, or question" issue
template is the place to publish what you find.
