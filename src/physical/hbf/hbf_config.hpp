#pragma once
#include <cstdint>
#include "physical/hbf/hbf_standard.hpp"
#include <string_view>

namespace hbfsim::physical::hbf {

struct HbfDeviceConfig {
    std::uint32_t speed_grade = 2;
    static constexpr auto standard = kStandard;
    std::uint32_t stacks = 1;
    std::uint32_t channels_per_stack = 16;
    // The organization OCP works its address map with (pages 22-23): a 2-bit
    // die field and a 4-bit bank field behind each channel.
    std::uint32_t dies_per_channel = 4;
    // How many UCIe channels one physical core die serves. The OCP address map
    // gives a channel a 4-bit bank field per die, so a die with more than 16
    // banks splits them into 16-bank slices, each addressed by its own channel
    // (as an HBM core die serves several channels). dies_per_channel then
    // counts the slices a channel addresses, and a stack holds
    // channels x dies_per_channel / channels_per_die physical dies. Every slice
    // keeps its own banks, sequencer and ECC port: this field only decides how
    // many slices fit in a stack. 0 shares a die among as few channels as the
    // speed grade's die count allows.
    std::uint32_t channels_per_die = 0;
    [[nodiscard]] std::uint32_t resolved_channels_per_die() const {
        if (channels_per_die) return channels_per_die;
        const auto slices = std::uint64_t{channels_per_stack} * dies_per_channel;
        const auto dies = physical::hbf::speed_grade(speed_grade).maximum_dies;
        std::uint32_t shared = 1;
        while (shared < channels_per_stack && (slices % shared || slices / shared > dies)) ++shared;
        return shared;
    }
    std::uint32_t planes_per_die = 16;
    std::uint32_t blocks_per_plane = 512;
    std::uint32_t pages_per_block = 256;
    std::uint64_t page_size_bytes = 4096;
    // Out-of-band (spare) bytes per page: ECC parity, reverse LPN mapping,
    // block status. Shares the page's wordline, so array timings are
    // unchanged. Flash-side raw transfers and ECC move page + OOB; decoded
    // SRAM and the external HBIO move payload only. Logical/physical byte
    // statistics stay data-area based.
    std::uint64_t oob_bytes_per_page = 224;
    std::uint32_t media_lanes_per_plane = 1;
    std::uint32_t page_buffer_banks_per_plane = 2;
    double t_read_page_ns = 4000.0;
    // Total NAND page-program time, including internal program verification.
    double t_program_page_ns = 75000.0;
    double t_erase_block_ns = 2'000'000.0;
    // ECC response latency is independent of pipeline throughput. The raw
    // bandwidth includes data + OOB codeword bytes and sets the initiation
    // interval of one shared decode/encode issue port per flash die.
    // The default 101.25 GB/s carries 96 GB/s of payload plus 224 B
    // OOB per 4 KiB page. These are assumptions, not vendor measurements.
    double ecc_decode_latency_ns = 500.0;
    double ecc_encode_latency_ns = 500.0;
    double ecc_decode_raw_bandwidth_GBps_per_die = 101.25;
    double ecc_encode_raw_bandwidth_GBps_per_die = 101.25;
    // Flash channel/media/page-buffer data bandwidths are raw codeword rates
    // (payload + OOB). The stack TSV uses one shared timeline for internal
    // command bytes and those raw codewords. HBIO is external payload
    // bandwidth and logic SRAM holds decoded payload.
    double channel_bandwidth_GBps = 101.25;
    [[nodiscard]] double hb_io_bandwidth_GBps() const {
        return channels_per_stack * physical::hbf::speed_grade(speed_grade).payload_GBps_per_channel;
    }
    double tsv_bandwidth_GBps = 1644.0;
    double media_lane_bandwidth_GBps = 2048.0;
    double logic_sram_bandwidth_GBps = 2048.0;
    double page_buffer_bandwidth_GBps = 2048.0;
    std::uint64_t command_address_bytes = 64;
    // Per-request dispatch cost of the stack's logic scheduler. HBM-class
    // PHYs issue a command every ~2 ns; at 4 KiB pages a 20 ns dispatch would
    // cap a stack at 200 GB/s and silently dominate the read fabric.
    double logic_scheduler_issue_ns = 2.0;
    double address_generation_ns = 5.0;
    double flash_tsu_issue_ns = 10.0;
    // Finite controller credits for page-granular foreground reads, per HBF
    // stack. A large memory-object request is split into page transactions and
    // every child holds one credit from translation admission through its
    // user-visible completion. This prevents one giant parent request from
    // bypassing the intended outstanding-work bound. The value is an explicit
    // architecture assumption, not a published HBF product parameter.
    std::uint64_t page_read_queue_depth_per_stack = 4096;
    // OCP 0.7.0 section 5.4.1: host-configured accumulation timeout and
    // product-specific outstanding logical-unit limit. These defaults are
    // model assumptions, not mandated OCP timing/capacity values.
    double write_accumulation_timeout_ns = 1'000'000.0;
    std::uint32_t outstanding_write_pages_per_channel = 64;
    // Stack thermal model after OCP HBF v0.7.0 sections 9.1-9.2 (Table 34,
    // Figure 36). One lumped RC node per stack stands for the junction
    // temperature the host reads through the IEEE 1500 TEMPERATURE
    // instruction; the Base-die firmware drives the four modes of Table 34
    // from that sensor:
    //   Normal   full performance.
    //   Light    entered when the sensor reaches thermal_throttle_c (LTT):
    //            media admissions are paced so dissipated power stays at
    //            the light budget below. Array timings (tR/tProg/tErase)
    //            are never rescaled; the firmware delays command issue.
    //            Released to Normal once the node cools below
    //            thermal_release_c (RTT).
    //   Severe   entered when the sensor reaches thermal_severe_c (STT)
    //            despite light throttling: CATTRIP is asserted, the AXI
    //            Ready signal is deasserted and no credits are given.
    //            Accepted commands complete normally; every later command
    //            waits until the node cools below LTT, which returns the
    //            stack to Light (Figure 36 cool-down). TMON.CES stays set.
    //   Shutdown reached at thermal_shutdown_c with CATTRIP asserted: the
    //            host sees a link error. The simulator fails closed with
    //            the stack, time and temperature instead of inventing
    //            completions for a device that has shut down.
    // Media operations deposit energy at admission; between deposits the
    // node decays toward ambient + neighbor_heat + static_power * R.
    // Disabled by default because enabling it changes completion times.
    bool thermal_enabled = false;
    double thermal_ambient_c = 45.0;
    // Junction-to-boundary resistance: the most that keeps an HBM4 stack in
    // the same package below 95 C at its rated bandwidth. Heat capacity of
    // the stack's silicon, base die and mold (0.2-0.4 J/C from the 775 um
    // stack geometry). Together a 0.27 s time constant.
    double thermal_resistance_c_per_w = 0.9;
    double thermal_capacitance_j_per_c = 0.3;
    // TTTEMP (MMIO 0x150) thresholds are register-encoded as
    // 60 C + value * 0.5 C over 60..123.5 C; the controller rejects values
    // off that grid. 85/80 C are study values, 95 C sits between LTT and
    // the 105 C junction maximum of section 9.1. None is a published
    // product value: the standard leaves all three implementation-specific.
    double thermal_throttle_c = 85.0;  // LTT, Light Throttling Temperature
    double thermal_release_c = 80.0;   // RTT, Release Throttling Temperature
    double thermal_severe_c = 95.0;    // STT, Severe Throttling Temperature
    // Section 9.1 bounds the operating junction range at 105 C. The
    // standard names no shutdown register, so this is the model's choice.
    double thermal_shutdown_c = 105.0;
    double thermal_static_power_w = 2.0;
    // Active energy per payload bit for a media page read/program (array
    // sense/program plus the on-stack data path), and per block erase.
    // Read anchors on the 8 pJ/bit measured on a hybrid-bonded 1 Tb flash
    // die (ISSCC 2025, as quoted by FlashAccel); program and erase follow
    // the die-current method of an SLC NAND data sheet (25 mA at 3.3 V
    // over the 75 us program and 2 ms erase of this profile family), scaled
    // onto the same anchor. Derivation and sources:
    // docs/reference/thermal-parameters.md and parameter-provenance.json.
    // The sustainable throttled bandwidth they imply is
    // pacing_power / energy_per_bit.
    double thermal_read_energy_pj_per_bit = 8.0;
    double thermal_program_energy_pj_per_bit = 150.0;
    double thermal_erase_energy_uj_per_block = 131.0;
    // Conducted boundary-temperature rise from package neighbors (the GPU
    // and HBM stacks sharing the interposer and cold plate) at the declared
    // operating load. The node decays toward
    // ambient + neighbor_heat + static_power * resistance: ambient stays
    // the documented coolant-supply reference while this term carries the
    // cross-heating assumption. Zero models a thermally isolated stack.
    double thermal_neighbor_heat_c = 0.0;
    // Media power budget per stack in Light mode. Zero derives the budget
    // whose equilibrium is LTT, (throttle_c - ambient_c - neighbor_heat_c)
    // / resistance minus static power: an ideal governor that holds the
    // node at LTT. An explicit budget above that level models a fixed
    // clock reduction that is not enough: the node keeps heating under
    // sustained load, reaches STT and enters Severe throttling.
    double thermal_throttle_power_w = 0.0;
    // Floor of the derived light budget once a package model raises a
    // stack's effective boundary so far that no media power could hold the
    // node at LTT. The governor then paces at this floor and the stack
    // creeps to STT, where severe throttling takes over (OCP 9.2).
    double thermal_minimum_light_budget_w = 0.5;
    // Boot/restore temperature state. false boots every stack at the idle
    // steady state, so short windows from cold are unaffected by the
    // model. true boots at LTT in Light mode with pacing already active:
    // the measured window is then an excerpt of sustained serving whose
    // thermal steady state pins the stack at its light-throttle ceiling.
    // The start state is an experiment initial-state boundary rather than
    // a device property, so system profiles keep it false and studies opt
    // in per row.
    bool thermal_start_at_ceiling = false;
};

} // namespace hbfsim::physical::hbf
