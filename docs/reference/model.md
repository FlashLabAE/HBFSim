# Physical and host model

> Status: Current
> Last reviewed: 2026-12-22

HBFSim is a causal memory-transaction simulator. Its current reference contract
is OCP HBF v0.7.0 (3 August 2026, 130 pages) and the public organization of
JEDEC HBM4 JESD270-4 (April 2025). This is not electrical, flit-level or complete
protocol conformance. All parameter evidence and unresolved requirements are
recorded in [parameter provenance](../../configs/parameter-provenance.json).

## Configuration ownership

`host::HbfConfig` contains `device` and `host` settings.
`physical::hbf::HbfDeviceConfig` describes grade, physical geometry, NAND, ECC,
internal data paths and the optional thermal model. `HbfHostConfig` describes
mapping, allocation, Host DRAM, write buffering, GC and zone management.
`HbfController` composes host management with the physical transaction pipeline.
`physical::hbf::HbfDevice` owns independent channel transport, program-order
state, completion visibility and the decoded bank caches. It contains no L2P,
allocator, GC or copyback implementation.

`physical::hbm::HbmConfig` separates `device`, `timing` and `controller` settings.
The current default is HBM4. Small test geometries are scaled experiments and
must not be described as shipping devices. HBF Grade does not select an HBM
generation.

## HBF external interface

The authoritative bandwidth choice is Table 2/4 on page 16:

| Grade | Maximum channels / core dies | x64 lane rate | Payload per channel | Maximum payload per stack |
|---|---:|---:|---:|---:|
| 1 | 8 / 8 | 8 GT/s | 48 GB/s | 384 GB/s |
| 2 | 16 / 16 | 16 GT/s | 96 GB/s | 1536 GB/s |
| 3 | 16 / 16 | 32 GT/s | 192 GB/s | 3072 GB/s |

All bandwidths are decimal. `64 × rate / 8 × 0.75` applies AXI efficiency once.
Each channel has independent receive and transmit resources. The physical page
selects the channel; a stack-wide bandwidth pool cannot move a transaction to a
less busy channel. Busy work sums over physical resources, so total byte count
divided by *per-channel* bandwidth is the conservation equation.

Pages 32 and 35 instead state 94 and 188 GB/s per module. This conflicts with
page 16 and remains an explicit uncertainty; no erratum has been obtained.
Internal NAND/ECC/TSV bandwidth does not automatically increase with Grade.

**Dies and Banks.** The specification works two organizations, which disagree.
Its density table (page 16) has 16 dies and 16 Banks per channel. Its address
map (pages 22-23) gives a channel a 4-bit Bank field and a 2-bit die field, so
four dies of 16 Banks, and `BUCCAP.NCDU` (pages 69-70) allows up to 16 dies. The
default stack follows the address map: the density table's 256 Banks would have
to sense a page in 0.68 us to fill the grade-2 interface, 1,024 Banks in 2.7 us.

Sixteen channels with four dies each fit a 16-high stack only if each die serves
four channels and gives each its own slice of 16 Banks. That is this project's
reading: the text does not say which channels a die serves.
`hbf-dies-per-channel` counts the slices behind a channel,
`hbf-channels-per-die` how many slices make up one die (0, the default, derives
the fewest that fit), and channels × dies per channel / channels per die must
stay within the Grade's core dies. Every slice keeps its own Banks, sequencer
and ECC port, so the second key only decides how many of them a stack can hold.

**Ceilings.** `hbfsim --describe-system` reports `hbf_limits`: for each
resource, the payload rate it could carry if every other one were free. The
array rate, for example, is Banks × page size / tR. The smallest value bounds
every steady stream, and heat bounds it further once the stack reaches its
throttle temperature. `python3 -m hbfsim limits` prints them.

## Read and program transactions

The device page is 4096 bytes. Host reads may have arbitrary byte ranges, but
the controller splits at page boundaries and covers both ends with aligned
64-byte device bursts. OOB bytes cross the internal raw channel and ECC only.
An erased raw page is an error; the host may synthesize an unmapped *logical*
page's erased value in its buffer without issuing a NAND read.

Each NAND bank has one ordered sense resource. Separate banks may overlap.
The raw page buffer, internal lane, channel, TSV, ECC and decoded SRAM retain
separate finite calendars. ECC initiation throughput is independent of response
latency. Program and erase are non-preemptible bank operations.

Each bank retains two decoded pages independently. A third page can evict a
prior page in that bank. Temporal fill/touch/invalidation records prevent a
future fill from appearing early and preserve already-issued responses during
backfilled scheduling. There is no configurable pooled stack cache or batch
sense-round mode. Concurrent reads that miss before a fill completes are not
silently converted into already-completed cache hits.

Physical programs append without skipped pages, and in page order in time
(OCP section 11.5.2.6): a page is issued no earlier than its block's previous
page and programs only after it, and a block returned by a reclaim is not
written before that reclaim finished. Requests are handled in arrival order,
yet one may reach the media later than a request handled after it (a
read-modify-write, a wait for an earlier write of the same LPN, a GC stall);
the next page of its block then waits (`wait_block_page_order` in traces,
scheduler queue wait in the breakdown). The device answers a page programmed
before its predecessor with write-order status 0x6.

Page zero automatically erases its block, including its first program after an
initial erased state. The one exception is the opt-in snapshot precondition
`hbf-initial-free-blocks-erased`
(default off): a freshly installed image declares its never-programmed blocks
already erased, as a controller's pre-erased free pool, so each such block's
first page-zero program skips the erase and its P/E cycle once; reused blocks
and blocks that saw a raw erase still autoerase, and persistent images refuse
unconsumed pre-erased blocks. Lifetime studies keep it off. A full
4096-byte payload crosses the device interface once at actual program issue;
the write response completes after the single NAND program interval. The current
array timings are 4 us for a read and 75 us for the complete program, including
internal verification. Host write buffering
can acknowledge earlier, but its completion is explicitly a host-buffer
acceptance and final drain accounts for destage.
The simulator also retains an explicit raw erase for low-level ordering and
wear diagnostics. It is not an additional OCP AXI transaction claim, and Host
GC and zone reset never use it to replace mandatory page-zero autoerase.

Ordinary host requests assemble complete pages. `ZONE_WRITE_BATCH` additionally
executes timed 64 B-aligned channel fragments through a device accumulator:
one 4 KiB buffer/credit per outstanding page, duplicate rejection (0x2), full
queue rejection (0x4), first-receipt timeout (0x5), and sequential-page checks
(0x6). Full pages share the ordinary ECC/TSV/NAND programming path; each accepted
command completes after program. Timeouts discard coverage without programming
or advancing the host allocation cursor. The batch starts and ends at a
completed IO frontier; it does not retain partial pages across batches.
Page-zero erase begins after complete assembly in this path. The timeout and
credit count are explicit configurable assumptions. The device exposes partial
read coverage/status, but interleaved reads within these write batches,
per-AXI-ID response queues, scratchpad SRAM writes, UCIe CRC/replay and packet
framing are not implemented.

## Host mapping, GC and wear

OCP section 11.4 excludes device GC and copyback. It does not prescribe a
particular host FTL. The simulator retains full-resident and bounded cached
mapping as host research policies. Cached mapping can use page, entry or affine
extent representations; those are alternative host algorithms for the same
physical medium, not compatibility modes.

Mapping metadata, write buffering, mapping scratch and one GC copy page per
active GC stack share a finite controller-storage capacity. Mapping and write
buffer accesses retain their per-stack latency and issue resources. This storage
budget is reserved at the top of the system's physical HBM address range and
subtracted from application capacity. A mapped HBF topology without HBM is
invalid; raw, unbuffered device-only traffic requires no host allocation.
There is no independent CPU DRAM device or configurable global payload port.
GC copying follows HBF read -> HBM write -> HBM read -> HBF program; the copy
slot remains occupied until destination ingress consumes its payload.

Controller-buffer transfers use a **channel-level HBM model**: burst-rounded
traffic is striped through the reserved HBM partitions and shares each HBM
pseudo-channel data calendar with application channel transfers. Interface
width, pin rate, bursts, bandwidth efficiency and active HBM channels determine
transfer service.
Future reservations leave earlier idle intervals usable. Buffer accesses retain
the explicit controller response-latency/issue assumptions; they do not expand
into DRAM row commands, model buffer row locality, or contribute row-hit counts.
This distinction is reported as `hbm-reserved-shared-data-channels`, not a claim
of command-level validation of controller traffic. Application accesses additionally
pay the aggregate access latency and direction-switch delay described below;
controller DMA retains its bus-service abstraction. Buffer bytes are included in physical HBM
totals and identified separately by `controller_buffer_*` / `host_hbm_*`.

Shared HBM calendars reclaim history only at a joint device frontier. The
session advances that frontier after servicing earlier HBM transfers and before
admitting the next ready transaction; reference event loops use their common
event time. Reclamation is lazy per channel, so a long batch does not retain
every expired gap or force every symmetric channel to materialize on each
admission. Speculative HBF completion times never advance this frontier, and
earlier idle intervals remain available until both paths have passed them.

A full page provided by a workload is not implicitly read from HBM again at
HBF ingress. A coalescing buffer is a separate, capacity-charged HBM copy: staging
writes it and flushing reads it once. Partial-page assembly and mapping/GC
payloads pay their own HBM transfers. Tiered application migration accesses
remain explicit and must not be relabeled as these controller copies.

Logical writes are copy-on-write. Mapping publications and invalidations obey
completion dependencies and block epochs. GC cannot reclaim a block containing
pending programs, unpublished mappings or outstanding reads. Reclaim releases
host allocation ownership; it does not erase the device. The next page-zero
program performs and counts the physical erase. Therefore GC runs, zone resets
and P/E cycles are different quantities. Free-page accounting denotes pages
available to the host allocator, including blocks that will autoerase on reuse.

Optional static wear leveling copies live pages through the same host/device
resources. Its destination selection includes the mandatory future page-zero
erase, while physical P/E counters advance only for an actual scheduled erase.
The raw physical path rejects implicit logical images and in-place logical
updates. Immutable static images remain useful as explicit no-mapping research
placements, with reserved physical ownership.

## Zones and persistent images

Host zones are equal-sized and block aligned. A zone swap is channel local,
requires both zones invalid and no outstanding I/O, and moves only the address
permutation held by the base die. Physical P/E histories never move with logical
zone names. The host may explicitly select the coldest-invalid-zone policy
before subsequent writes. RESET only releases host allocation state; it does
not implicitly remap, erase or copy data.

The persistent image format is **v9**. It stores physical geometry, mapping and
allocation state (including the host mapping organization's state), block wear,
ownership and the zone permutation. Restore starts
a new timing origin and distinguishes inherited wear from workload erases. Old
images are rejected; no legacy reader or compatibility switch is retained.
An installed initial image represents explicitly supplied completed data, not
free writes performed inside the measured window.

## HBM4

The reference stack has 32 channels, two pseudochannels per channel, 64 DQ bits
per channel, and 8 Gb/s per pin: 2048 GB/s of raw DQ bandwidth. The default
organization uses 16 bank groups with four banks per pseudochannel, following
primary HBM4 IP documentation. Capacity is a system choice (48 GiB per stack in
the full profile), with separately labeled scaled test profiles.

The sole timing implementation is `channel-aggregate-v2`. An application request
retains exact burst-rounded bytes per pseudochannel under the existing address
map. Consecutive groups of 4 pseudochannels share a finite arbitration queue
and data calendar. A group's duration is its busiest lane's demand: isolated
transfer bandwidth is preserved, while disjoint concurrent accesses inside a
group can serialize. `hbm-service-group-channels=1` is a sensitivity setting
of the same implementation. Default access latencies are 42 ns for reads and 38 ns for
writes; service uses 94% of raw interface bandwidth, with an 8 ns application
read/write direction-switch delay. These values are explicit modeling assumptions.

Transfers round-robin in at most 4096 B per-channel quanta. A lone pending
request can combine consecutive quanta up to a known external-event boundary
or reserved DMA interval. Parent completion stops advancement so dependent HBF
and compute work can become ready. This avoids expanding every 32 B burst while
retaining channel contention, backpressure, capacity and transaction dependencies.
The 4 KiB quantum is retained because larger quanta gave little extra speed
after grouping and substantially distorted short-request queueing. This is an
HBM arbitration approximation, not an approximation of HBF pages or commands.
On paired mixed serving batches the grouped model reproduced the ungrouped
channel model's makespan within a few percent while running several times
faster; the residual is queueing detail inside a service group.

ACT/PRE/RD/WR scheduling, row hits/conflicts, bank timing constraints and periodic
refresh events have been removed. Their average cost is approximated by access
latency and bandwidth efficiency; detailed row/refresh counters are no longer
reported. Bank coordinates remain only as address-map geometry. This model is
suited to HBF-focused system studies, not DRAM controller or row-locality claims.
Public organization evidence does not calibrate these timing parameters; the
aggregate latency and efficiency defaults are declared assumptions, listed with
their sensitivity in the [configuration catalog](../../configs/README.md#hbm).

## Thermal, reliability and evidence limits

The HBF stack thermal model follows OCP HBF v0.7.0 section 9.2 (Table 34 and
Figure 36). One lumped RC node per stack stands for the junction temperature
the host reads through the IEEE 1500 TEMPERATURE instruction. Media reads,
programs and erases deposit per-operation energy at admission, and between
deposits the node decays toward the local boundary (ambient plus the declared
neighbor heat) plus static power times thermal resistance. The Base-die
firmware drives four modes from that sensor:

| Mode | Entry on heat-up | Exit on cool-down | Effect in the model |
|---|---|---|---|
| Normal | — | — | Full performance. |
| Light throttling | Sensor reaches LTT (`hbf-thermal-throttle-c`). | Sensor cools below RTT (`hbf-thermal-release-c`). | Media admissions are paced so dissipated power stays at the light budget (`hbf-thermal-throttle-power-w`; zero derives the budget whose equilibrium is LTT). Array timings are never rescaled. |
| Severe throttling | Sensor reaches STT (`hbf-thermal-severe-c`) despite light throttling. | Sensor cools below LTT. | CATTRIP is asserted, AXI Ready is deasserted and no credits are given: accepted commands complete, and every later host command (reads, writes, GC and mapping traffic) waits for the exact RC crossing below LTT. The TMON.CES bit stays set. |
| Shutdown | Sensor reaches `hbf-thermal-shutdown-c` with CATTRIP asserted. | — | The host sees a link error. The simulation fails closed and names the stack, time and temperature. |

RTT, LTT and STT are the TTTEMP register fields at MMIO 0x150, encoded as
60 C + n × 0.5 C over 60–123.5 C. The controller rejects thresholds off that
grid or out of the RTT < LTT < STT < shutdown order, and rejects an idle
steady state at or above RTT because such a stack could never leave
throttling. The light-ceiling start state
(`hbf-thermal-start-state=throttle-ceiling`) boots every stack at LTT in
Light mode. Telemetry reports paced and halted media operations, light and
severe entries (a severe entry is a CATTRIP assertion), pacing and halt waits,
the time spent in each throttling mode, media energy, the projected peak and
final temperatures, and the stacks in Light, in Severe and with the sticky
CATTRIP event bit.

**HBM stacks and the package.** Each HBM stack has the same kind of lumped
node: every byte the device serves deposits its read or write energy per bit
(DRAM core and data path; the host PHY is outside the stack), static power
holds the idle offset, and the node relaxes toward its boundary through one
resistance. HBM timing never depends on its temperature; the node reports the
projected temperatures and the stack-time above the DRAM refresh-doubling and
limit temperatures. With `package-thermal-enable` the GPU die, the HBM stacks
and the HBF stacks form one linear thermal network: each node keeps its path
to the coolant, symmetric conductances join the node classes (every HBF stack
to every HBM stack, every stack to the GPU, stacks within a class), and at
each update instant every stack receives the environment its neighbors impose,
1/R_eff = 1/R + Σg and T_eff = R_eff (T_amb/R + Σ g T_j). Between updates each
node still relaxes toward a fixed asymptote with a fixed time constant, so the
closed forms above stay exact; the light budget a stack derives follows its
current environment, floored by `hbf-thermal-minimum-light-budget-w`, and a
CATTRIP halt that its environment can never lift fails the session closed. The
GPU node is a constant power behind its own resistance. The network boots at
its idle steady state, every stack at static power and the GPU at its power,
solved as the linear system before the first operation, so a coupled run
starts where a powered package rests rather than at each stack's isolated
idle; an HBF ceiling start keeps LTT and the rest of the network settles
around it. One coolant per package: the stacks declare the same ambient as
the network and no neighbor heat of their own, because the network supplies
the neighbors, so the `thermal-boundary` overlays do not combine with the
package overlays and the engine refuses either conflict. Two topologies are
modeled: HBF beside the GPU, where HBF
traffic heats only the HBF stack, and HBF cascaded behind an HBM base die
(`package-hbf-topology=cascaded`), where every HBF payload byte also deposits
link-PHY energy in that HBM stack. Peer and Tiered placements therefore couple
differently without any mode-specific rule: Tiered fills write every HBF byte
into HBM and read it back, so its HBM heat rises with HBF misses, while Peer
reads HBF directly and its HBM heat is the hits alone. The package model runs
in simulation sessions; the reference scenarios refuse it.

The energy costs, R and C are derived from published measurements, data-sheet
currents, stack geometry and what an HBM4 stack in the same package needs rather
than from an HBF product, and the boundary and the initial temperature are
experiment assumptions;
[HBF thermal parameters](thermal-parameters.md) records each derivation, its
range and what the values imply. 85/80 C are study choices; the 95 C STT is a
study choice between LTT and the section 9.1 junction maximum of 105 C, which
the model uses as its shutdown point because the standard names no shutdown
register. With a fixed
boundary and the derived light budget, a stack settles at LTT and never
reaches STT; severe throttling appears when an explicit light budget exceeds
the sustainable level, which models a fixed clock reduction that is not
enough. Register access, the 9-bit sensor encoding, maintenance-only commands
during a halt, error-code 0x9 completions and link-error signalling are not
modeled, and the model does not establish thermal safety or compliance.

The standard specifies a 0–105 C junction operating range and 24-hour powered
retention at 85 C. Product-specific MAXPEC and read-disturb limits cannot be
inferred from those statements. Retention failures, host refresh, disturb
counters, spare/bad-block management, MMIO/IEEE1500 and link faults are outside
this transaction model. `python3 -m hbfsim workload` estimates the wear of
refresh and read-disturb rewrites by arithmetic, from limits the user states,
and adds none of it to the simulated time. Persistence tests prove simulator state continuity,
not indefinite physical flash retention.

## Composition and measurements

`SimulationSession` executes generic memory requests and dependencies; ServeLoop
owns models, tokens, layout and placement. HBM/HBF slot replacement, explicit
D2D migration and external backing are system compositions. External storage
keeps its own directional transport, controller, media and cache resources.
The host GC buffer is not an unreported extra HBM slot.

Eight reference policies are available: `all-hbm`, `all-hbf`, `flat`, `direct-read`,
`hbf-streaming`, `external-streaming`, `demand-fill`, and `reuse-filtered`.
Their routing and capacity boundaries are specified in the
[scenario reference](scenarios.md); they share these physical device models.

Report host acknowledgement and drained completion separately, plus logical
bytes, physical reads/programs, mapping traffic, Host DRAM work and real P/E
counts. Summary schema **v19**, full resolved configuration, source and binary
hashes, and input trace hashes bind comparisons to the actual implementation.
A bounded memory trace is not a complete LLM latency or throughput result.
