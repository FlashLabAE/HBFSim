// The per-stack bandwidth ceilings against the device they describe: the
// default numbers by hand, the stack geometries the OCP address map allows,
// and simulated streams that must approach the binding ceiling and never pass it.
#include "../../verification/probes/hbf_with_hbm.hpp"
#include "host/hbf_bandwidth_limits.hpp"
#include "physical/hbf/hbf_device.hpp"

#include <algorithm>
#include <cmath>
#include <functional>
#include <iostream>
#include <limits>
#include <stdexcept>
#include <string>
#include <vector>

using namespace hbfsim::physical;
using hbfsim::host::derive_bandwidth_limits;
using hbfsim::host::HbfConfig;
using hbfsim::verification::HbfWithHbm;

namespace {

void require(bool condition, const std::string& message) {
    if (!condition) throw std::runtime_error(message);
}

void close(double actual, double expected, const std::string& what) {
    require(std::abs(actual - expected) <= 1e-9 * std::max(1.0, std::abs(expected)),
        what + ": got " + std::to_string(actual) + ", expected " + std::to_string(expected));
}

std::string rejection(const hbf::HbfDeviceConfig& config) {
    try { hbf::HbfDevice device(config); }
    catch (const std::invalid_argument& error) { return error.what(); }
    return {};
}

HbfConfig stack(std::uint32_t dies_per_channel, std::uint32_t channels_per_die) {
    HbfConfig config;
    config.device.stacks = 1;
    config.device.dies_per_channel = dies_per_channel;
    config.device.channels_per_die = channels_per_die;
    config.device.blocks_per_plane = 16;
    config.host.write_coalescing_enabled = false;
    return config;
}

void default_ceilings_by_hand() {
    HbfConfig config;
    config.device.thermal_enabled = true;
    const auto limits = derive_bandwidth_limits(config);
    require(limits.banks_per_stack == 1024 && limits.dies_per_stack == 16, "default stack shape");
    close(limits.read.array, 1024 * 4096.0 / 4000.0, "array read");
    // A block's 2 ms erase is shared by its 256 programs.
    close(limits.program.array, 1024 * 4096.0 / (75000.0 + 2e6 / 256), "array program");
    // 224 B of parity travel with 4 KiB on the channel, TSV and ECC, and the
    // TSV carries the 64 B command as well.
    close(limits.read.raw_channel, 16 * 101.25 * 4096 / 4320, "raw channel");
    close(limits.read.ecc, 64 * 101.25 * 4096 / 4320, "one ECC decoder per die slice");
    close(limits.read.tsv, 1644.0 * 4096 / 4384, "TSV");
    close(limits.read.interface, 1536, "grade 2 interface");
    close(*limits.mapping_lookup, 4096 / 5.0, "one lookup worker per stack at 5 ns");
    // (85 - 45) C / 0.9 C/W - 2 W, against 8 pJ/bit.
    const double budget_w = 40 / 0.9 - 2;
    close(*limits.light_budget_w, budget_w, "light budget");
    close(*limits.read.thermal, budget_w / 0.064, "heat-soaked reads");

    config.device.thermal_enabled = false;
    config.host.mapping_compute_workers = 4;
    config.host.ctrl_dram_issue_ns = 2;
    const auto pooled = derive_bandwidth_limits(config);
    require(!pooled.read.thermal && !pooled.light_budget_w, "no thermal ceiling without the model");
    close(*pooled.mapping_lookup, 4096 / 2.0, "the mapping port binds once four workers share a stack");
    config.host.mapping_organization = hbfsim::host::MappingOrganization::Extent;
    require(!derive_bandwidth_limits(config).mapping_lookup,
        "extent mapping has no per-page lookup ceiling");
}

void stack_geometries() {
    auto config = stack(4, 4).device;
    require(rejection(config).empty(), "16 channels x 4 dies x 16 banks on 16 shared dies");
    require(derive_bandwidth_limits(stack(4, 4)).banks_per_stack == 1024, "1024 banks per stack");
    require(derive_bandwidth_limits(stack(4, 4)).dies_per_stack == 16, "four slices per die");

    // Left at 0, a die is shared by no more channels than the die count requires.
    struct Derived { std::uint32_t grade, channels, dies_per_channel, channels_per_die, dies; };
    for (const auto& expected : {Derived{2, 16, 1, 1, 16}, Derived{2, 16, 2, 2, 16},
             Derived{2, 16, 3, 3, 16}, Derived{2, 16, 4, 4, 16}, Derived{2, 16, 16, 16, 16},
             Derived{1, 8, 4, 4, 8}, Derived{2, 15, 4, 4, 15}, Derived{2, 1, 1, 1, 1}}) {
        auto derived = stack(expected.dies_per_channel, 0);
        derived.device.speed_grade = expected.grade;
        derived.device.channels_per_stack = expected.channels;
        require(rejection(derived.device).empty(), "a derived stack is valid");
        require(derived.device.resolved_channels_per_die() == expected.channels_per_die,
            "channels sharing a die");
        require(derive_bandwidth_limits(derived).dies_per_stack == expected.dies, "derived die count");
    }
    auto tall = stack(16, 0).device;
    tall.speed_grade = 1;
    tall.channels_per_stack = 8;
    require(rejection(tall).find("needs 16 core dies") != std::string::npos,
        "sixteen dies per channel cannot fit a grade 1 stack however they are shared");

    config.channels_per_die = 1;
    require(rejection(config).find("needs 64 core dies") != std::string::npos,
        "four private dies per channel do not fit a 16-high stack");
    config.channels_per_die = 2;
    require(rejection(config).find("needs 32 core dies") != std::string::npos, "nor do 32 dies");
    config.channels_per_die = 3;
    require(!rejection(config).empty(), "64 slices do not divide into three-channel dies");
    for (const auto invalid : {17u, std::numeric_limits<std::uint32_t>::max()}) {
        config.channels_per_die = invalid;
        require(!rejection(config).empty(), "channels per die outside the channel count");
    }

    // BUCCAP.NCDU reaches 16 dies behind one channel.
    auto narrow = stack(16, 1).device;
    narrow.channels_per_stack = 1;
    require(rejection(narrow).empty(), "one channel with sixteen dies");
    narrow.dies_per_channel = 17;
    require(!rejection(narrow).empty(), "seventeen dies per channel");
    auto grade1 = stack(1, 1).device;
    grade1.speed_grade = 1;
    grade1.channels_per_stack = 8;
    require(rejection(grade1).empty(), "grade 1 stacks eight dies");
    grade1.dies_per_channel = 2;
    require(!rejection(grade1).empty(), "grade 1 cannot stack sixteen");
    grade1.channels_per_die = 2;
    require(rejection(grade1).empty(), "eight dies of 32 banks");
}

// One long read served from t = 0, in payload GB/s.
double stream_rate(const HbfConfig& config, AddressSpace space, std::uint64_t pages) {
    HbfWithHbm hbf(config);
    const auto& d = config.device;
    const auto banks = std::uint64_t{d.channels_per_stack} * d.dies_per_channel * d.planes_per_die;
    if (space == AddressSpace::Static)
        hbf.reserve_static_physical_block_extent(0, static_cast<std::uint32_t>(
            (pages + banks * d.pages_per_block - 1) / (banks * d.pages_per_block)));
    else
        hbf.prepopulate_mutable_logical_page_range(0, pages);
    const auto bytes = pages * d.page_size_bytes;
    const auto done = hbf.issue(PhysicalRequest{
        .id = "stream", .tier = Tier::HBF, .op = Op::Read, .address_space = space,
        .trace = TraceConfig{.mode = TraceMode::Off}, .arrival_ns = 0, .addr = 0, .bytes = bytes});
    return static_cast<double>(bytes) / done.finish_ns;
}

void streams_reach_the_binding_ceiling() {
    struct Case { const char* name; AddressSpace space; HbfConfig config; double ceiling; };
    std::vector<Case> cases;
    const auto add = [&](const char* name, AddressSpace space, HbfConfig config,
                         const std::function<double(const hbfsim::host::HbfBandwidthLimits&)>& pick) {
        const auto limits = derive_bandwidth_limits(config);
        const auto ceiling = pick(limits);
        double binding = std::min({limits.read.array, limits.read.sequencer, limits.read.ecc,
            limits.read.raw_channel, limits.read.tsv, limits.read.logic_sram,
            limits.read.interface, limits.read_credits});
        if (space == AddressSpace::Logical) binding = std::min(binding, *limits.mapping_lookup);
        close(ceiling, binding, std::string(name) + " is not the binding ceiling of its fixture");
        cases.push_back({name, space, config, ceiling});
    };
    add("array", AddressSpace::Static, stack(1, 1), [](const auto& l) { return l.read.array; });
    add("array of shared dies", AddressSpace::Static, stack(4, 4),
        [](const auto& l) { return l.read.array; });
    auto fast = stack(4, 4);
    fast.device.t_read_page_ns = 1000;
    add("host L2P lookup", AddressSpace::Logical, fast, [](const auto& l) { return *l.mapping_lookup; });
    auto grade3 = fast;
    grade3.device.speed_grade = 3;
    add("grade 2 data path behind a grade 3 interface", AddressSpace::Static, grade3,
        [](const auto& l) { return std::min({l.read.ecc, l.read.raw_channel, l.read.tsv}); });
    grade3.device.channel_bandwidth_GBps *= 2;
    grade3.device.tsv_bandwidth_GBps *= 2;
    grade3.device.ecc_decode_raw_bandwidth_GBps_per_die *= 2;
    add("logic SRAM", AddressSpace::Static, grade3, [](const auto& l) { return l.read.logic_sram; });
    // Credits bound the stream through the unloaded latency, so the bound is
    // tight only while the sense time dominates queueing on the data path.
    grade3.device.t_read_page_ns = 4000;
    grade3.device.page_read_queue_depth_per_stack = 256;
    add("read credits", AddressSpace::Static, grade3, [](const auto& l) { return l.read_credits; });
    for (const auto& c : cases) {
        const auto rate = stream_rate(c.config, c.space, 256 * 1024);
        std::cout << c.name << ": ceiling " << c.ceiling << " GB/s, simulated " << rate << " GB/s\n";
        require(rate <= c.ceiling * (1 + 1e-9), std::string(c.name) + ": simulated above its ceiling");
        require(rate >= c.ceiling * 0.9, std::string(c.name) + ": simulated far below its ceiling");
    }
}

void fractional_port_time_keeps_the_mapping_ledger() {
    // 0.1 ns has no exact binary value: a few hundred thousand additions drift
    // past a fixed 1e-12 relative tolerance although no work was lost.
    constexpr std::uint64_t pages = 256 * 1024;
    double accumulated = 0;
    for (std::uint64_t i = 0; i < pages; ++i) accumulated += 0.1;
    require(std::abs(accumulated - pages * 0.1) > pages * 0.1 * 1e-12,
        "the fixture no longer accumulates a rounding error worth testing");
    auto config = stack(1, 1);
    config.host.ctrl_dram_issue_ns = 0.1;
    HbfWithHbm hbf(config);
    hbf.prepopulate_mutable_logical_page_range(0, pages);
    (void)hbf.issue(PhysicalRequest{
        .id = "stream", .tier = Tier::HBF, .op = Op::Read, .address_space = AddressSpace::Logical,
        .trace = TraceConfig{.mode = TraceMode::Off}, .arrival_ns = 0, .addr = 0,
        .bytes = pages * 4096});
    require(hbf.stats().mapping_lookup_ops == pages, "every page is looked up once");
}

} // namespace

int main() {
    try {
        default_ceilings_by_hand();
        stack_geometries();
        streams_reach_the_binding_ceiling();
        fractional_port_time_keeps_the_mapping_ledger();
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
    std::cout << "HBF bandwidth ceilings and stack geometries passed\n";
}
