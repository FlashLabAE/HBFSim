#include "host/hbf_bandwidth_limits.hpp"

#include <algorithm>

namespace hbfsim::host {
namespace {

using physical::transfer_time_ns;

// pJ per payload bit to W per GB/s.
double watts_per_GBps(double pj_per_bit) {
    return pj_per_bit * 8.0 * 1e-3;
}

} // namespace

double thermal_light_budget_w(
    const physical::hbf::HbfDeviceConfig& device,
    double boundary_c,
    double resistance_c_per_w) {
    if (device.thermal_throttle_power_w > 0.0) {
        return device.thermal_throttle_power_w;
    }
    const double derived = (device.thermal_throttle_c - boundary_c) / resistance_c_per_w -
        device.thermal_static_power_w;
    return std::max(derived, device.thermal_minimum_light_budget_w);
}

HbfBandwidthLimits derive_bandwidth_limits(const HbfConfig& config) {
    const auto& d = config.device;
    const double page = static_cast<double>(d.page_size_bytes);
    const auto wire_bytes = d.page_size_bytes + d.oob_bytes_per_page;
    const double payload = page / static_cast<double>(wire_bytes);
    const auto die_slices = std::uint64_t{d.channels_per_stack} * d.dies_per_channel;
    const double slices = static_cast<double>(die_slices);
    const auto grade = physical::hbf::speed_grade(d.speed_grade);

    HbfBandwidthLimits limits;
    limits.banks_per_stack = die_slices * d.planes_per_die;
    limits.dies_per_stack = die_slices / d.resolved_channels_per_die();
    const double banks = static_cast<double>(limits.banks_per_stack);

    HbfDirectionLimits shared;
    shared.sequencer = slices * page / d.flash_tsu_issue_ns;
    shared.raw_channel = d.channels_per_stack * d.channel_bandwidth_GBps * payload;
    shared.tsv = d.tsv_bandwidth_GBps * page /
        static_cast<double>(wire_bytes + d.command_address_bytes);
    shared.logic_sram = d.logic_sram_bandwidth_GBps;
    shared.interface = d.hb_io_bandwidth_GBps();
    limits.read = shared;
    limits.program = shared;

    const double lane_ns = transfer_time_ns(wire_bytes, d.media_lane_bandwidth_GBps);
    const double buffer_ns = transfer_time_ns(wire_bytes, d.page_buffer_bandwidth_GBps);
    limits.read.array = banks * page / std::max({
        d.t_read_page_ns,
        lane_ns / d.media_lanes_per_plane,
        buffer_ns / d.page_buffer_banks_per_plane});
    limits.program.array = banks * page /
        (d.t_program_page_ns + d.t_erase_block_ns / d.pages_per_block);
    limits.read.ecc = slices * d.ecc_decode_raw_bandwidth_GBps_per_die * payload;
    limits.program.ecc = slices * d.ecc_encode_raw_bandwidth_GBps_per_die * payload;

    const double unloaded_ns = d.t_read_page_ns + d.flash_tsu_issue_ns + lane_ns + buffer_ns +
        transfer_time_ns(d.command_address_bytes, grade.payload_GBps_per_channel) +
        transfer_time_ns(d.command_address_bytes, d.tsv_bandwidth_GBps) +
        transfer_time_ns(d.command_address_bytes, d.channel_bandwidth_GBps) +
        transfer_time_ns(wire_bytes, d.channel_bandwidth_GBps) +
        transfer_time_ns(wire_bytes, d.tsv_bandwidth_GBps) + d.ecc_decode_latency_ns +
        transfer_time_ns(d.page_size_bytes, d.logic_sram_bandwidth_GBps) +
        transfer_time_ns(d.page_size_bytes, grade.payload_GBps_per_channel);
    limits.read_credits =
        static_cast<double>(d.page_read_queue_depth_per_stack) * page / unloaded_ns;

    const auto& h = config.host;
    if (h.mapping_organization == MappingOrganization::Page && h.mapping_sram_bytes == 0) {
        const double port = page / h.ctrl_dram_issue_ns;
        const double workers = h.mapping_compute_workers ?
            static_cast<double>(h.mapping_compute_workers) / d.stacks : 1.0;
        limits.mapping_lookup = h.mapping_control_compute_ns > 0.0 ?
            std::min(port, workers * page / h.mapping_control_compute_ns) : port;
    }

    if (d.thermal_enabled) {
        const double budget = thermal_light_budget_w(
            d, d.thermal_ambient_c + d.thermal_neighbor_heat_c, d.thermal_resistance_c_per_w);
        const double erase_pj_per_bit = d.thermal_erase_energy_uj_per_block * 1e6 /
            (static_cast<double>(d.pages_per_block) * page * 8.0);
        limits.light_budget_w = budget;
        limits.read.thermal = budget / watts_per_GBps(d.thermal_read_energy_pj_per_bit);
        limits.program.thermal = budget /
            watts_per_GBps(d.thermal_program_energy_pj_per_bit + erase_pj_per_bit);
    }
    return limits;
}

} // namespace hbfsim::host
