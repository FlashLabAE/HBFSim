#pragma once

#include "host/hbf_config.hpp"

#include <cstdint>
#include <optional>

namespace hbfsim::host {

// Steady-state payload ceilings of one HBF stack in GB/s. Each value is what
// one resource of the resolved configuration could carry if every other
// resource were free, so the smallest applicable value bounds any sustained
// stream. No queueing, refresh, GC or access pattern enters: a simulated run
// can be slower than its ceiling, never faster.
struct HbfDirectionLimits {
    // Every bank sensing (or programming, with the erase its blocks need)
    // back to back.
    double array = 0.0;
    // One flash transaction per die per hbf-flash-tsu-issue-ns.
    double sequencer = 0.0;
    double ecc = 0.0;
    double raw_channel = 0.0;
    // The TSV also carries each page's command.
    double tsv = 0.0;
    double logic_sram = 0.0;
    // Payload rate of the OCP speed grade in this direction.
    double interface = 0.0;
    // Media energy against the light-throttle budget, which is what a
    // heat-soaked stack may dissipate. Absent when the thermal model is off.
    std::optional<double> thermal;
};

struct HbfBandwidthLimits {
    std::uint64_t banks_per_stack = 0;
    std::uint64_t dies_per_stack = 0;
    HbfDirectionLimits read;
    HbfDirectionLimits program;
    // Little's law on hbf-page-read-queue-depth-per-stack: the credits over
    // the unloaded latency of one page read.
    double read_credits = 0.0;
    // Host L2P lookups, one per 4 KiB page of an HBF_LOGICAL access; static
    // and raw physical reads do not pay it. Absent when the mapping
    // organization does not translate page by page.
    std::optional<double> mapping_lookup;
    std::optional<double> light_budget_w;
};

[[nodiscard]] HbfBandwidthLimits derive_bandwidth_limits(const HbfConfig& config);

// Media power a stack may dissipate in light throttling: the explicit budget,
// or the power that holds the node at LTT behind this boundary.
[[nodiscard]] double thermal_light_budget_w(
    const physical::hbf::HbfDeviceConfig& device,
    double boundary_c,
    double resistance_c_per_w);

} // namespace hbfsim::host
