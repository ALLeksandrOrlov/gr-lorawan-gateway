"""Synchronize packets whose preambles cross small scheduler input chunks.

The offsets cover either side of a quarter-symbol boundary. In particular,
late preamble detection must retain the preceding samples instead of reading
before the current input pointer. These are scheduler/decoder regressions;
generated IQ does not independently establish hardware interoperability.
"""

import shutil
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest

pytestmark = pytest.mark.radio


# The harness invokes the installed native block with exactly the advertised
# input. Guard pages make reads before/after that input fail deterministically,
# rather than depending on what happens to occupy a GNU Radio ring buffer.
NATIVE_HARNESS = r"""
#include <gnuradio/lora_sdr/frame_sync.h>
#include <gnuradio/lora_sdr/utilities.h>
#include <gnuradio/io_signature.h>
#include <gnuradio/block_detail.h>
#include <iostream>
#include <fstream>
#include <volk/volk.h>
#include <sys/mman.h>
#include <unistd.h>
#include <cassert>
#include <string>

// Inspect private state only in this native contract test. The implementation
// itself is the installed library, reached through its public virtual methods.
#define private public
#include "frame_sync_impl.h"
#undef private

using namespace gr::lora_sdr;

int main(int argc, char** argv)
{
    assert(argc == 2);
    const std::string mode(argv[1]);
    auto block = frame_sync::make(868900000, 125000, 7, false, {0x34}, 4, 8);
    auto& state = *static_cast<frame_sync_impl*>(block.get());
    const int bins = 128, symbol = 512, oversampling = 4;
    state.m_state = frame_sync_impl::SYNC;
    state.symbol_cnt = frame_sync_impl::NET_ID1;
    state.k_hat = bins - 1;

    if (mode == "forecast") {
        for (int coarse = 0; coarse < bins; ++coarse) {
            state.k_hat = coarse;
            gr_vector_int required(1);
            block->forecast(bins, required);
            assert(required[0] >= symbol + oversampling / 2 + coarse * oversampling);
        }
        return 0;
    }

    const bool history = mode == "history";
    const bool insufficient = mode == "short_input";
    const int count = history || insufficient ? symbol + 2 * oversampling : 2 * symbol;
    const size_t page = sysconf(_SC_PAGESIZE);
    const size_t data_pages = (count * sizeof(gr_complex) + page - 1) / page;
    const size_t mapping_size = (data_pages + 2) * page;
    auto* mapping = static_cast<char*>(mmap(nullptr, mapping_size, PROT_NONE,
        MAP_PRIVATE | MAP_ANON, -1, 0));
    assert(mapping != MAP_FAILED);
    assert(mprotect(mapping + page, data_pages * page, PROT_READ | PROT_WRITE) == 0);
    // History checks protect the left edge; lookahead checks protect the right.
    auto* input = reinterpret_cast<gr_complex*>(history ? mapping + page :
        mapping + (data_pages + 1) * page - count * sizeof(gr_complex));
    for (int i = 0; i < count; ++i)
        input[i] = gr_complex(i + 1, -i);

    auto detail = gr::make_block_detail(1, 1);
    auto input_buffer = gr::make_buffer(65536, sizeof(gr_complex), 1, 1);
    detail->set_input(0, gr::buffer_add_reader(input_buffer, 0));
    input_buffer->update_write_pointer(count);
    detail->set_output(0, gr::make_buffer(65536, sizeof(gr_complex), 1, 1));
    block->set_detail(detail);

    state.m_sto_frac = 0;
    state.cfo_frac_sto_frac_est = true;
    state.additional_upchirps = 0;
    std::fill(state.CFO_frac_correc.begin(), state.CFO_frac_correc.end(), gr_complex(1, 0));
    const int coarse = history ? 100 : 0;
    for (int i = 0; i < bins; ++i)
        input[oversampling / 2 + oversampling * i] = state.m_upchirp[i] *
            std::polar(1.0f, static_cast<float>(2 * M_PI * coarse * i / bins));

    std::vector<gr_complex> wanted(symbol / 4);
    if (history) {
        state.m_state = frame_sync_impl::DETECT;
        state.symbol_cnt = state.m_n_up_req - 1;
        state.bin_idx = coarse;
        std::fill(state.preamb_up_vals.begin(), state.preamb_up_vals.end(), coarse);
        for (size_t i = 0; i < state.preamble_raw_up.size(); ++i)
            state.preamble_raw_up[i] = gr_complex(-10000 - i, 20000 + i);
        // Construct the continuous history independently, before work stores
        // this final detected symbol. Its aligned prefix begins 16 samples
        // before the current input pointer for coarse=100.
        auto history_samples = state.preamble_raw_up;
        const int current_start = (state.m_n_up_req - 1) * symbol;
        std::copy(input + oversampling / 2, input + oversampling / 2 + symbol,
            history_samples.begin() + current_start);
        const int aligned_start = symbol - coarse * oversampling;
        const int previous_quarter = current_start - oversampling / 2 + aligned_start - symbol / 4;
        std::copy_n(history_samples.begin() + previous_quarter, wanted.size(), wanted.begin());
    } else if (!insufficient) {
        std::copy(input + 3 * symbol / 4, input + symbol, wanted.begin());
    }

    std::vector<gr_complex> output(bins);
    gr_vector_int available{count};
    gr_vector_const_void_star inputs{input};
    gr_vector_void_star outputs{output.data()};
    const auto prefix_before = state.net_id_samp;
    const int produced = block->general_work(bins, available, inputs, outputs);
    assert(produced == (insufficient ? 0 : gr::block::WORK_CALLED_PRODUCE));
    if (insufficient)
        assert(state.net_id_samp == prefix_before);
    else
        assert(std::equal(wanted.begin(), wanted.end(), state.net_id_samp.begin()));
    munmap(mapping, mapping_size);
}
"""


NATIVE_CMAKE = """
cmake_minimum_required(VERSION 3.16)
project(sync_input_bounds LANGUAGES CXX)
set(ENABLE_PYTHON OFF CACHE BOOL "")
set(ENABLE_TESTING OFF CACHE BOOL "")
find_package(Gnuradio CONFIG REQUIRED)
find_library(LORA_SDR_LIBRARY NAMES gnuradio-lora_sdr REQUIRED)

add_executable(sync_bounds sync_bounds.cc)
target_include_directories(sync_bounds PRIVATE
    "${LORA_SOURCE_DIR}/lib" "${LORA_SOURCE_DIR}/include")
# Imported runtime/dependency targets supply the ABI-sensitive GR, spdlog,
# and fmt definitions belonging to this installation, including on Linux.
target_link_libraries(sync_bounds PRIVATE
    "${LORA_SDR_LIBRARY}" gnuradio::gnuradio-runtime)
"""


@pytest.fixture(scope="module")
def native_harness(tmp_path_factory):
    pytest.importorskip("gnuradio")
    compiler = shutil.which("c++")
    cmake = shutil.which(str(Path(sys.prefix) / "bin/cmake")) or shutil.which("cmake")
    root = Path(__file__).resolve().parents[1]
    source = root / ".tools/gr-lora_sdr-fbbf6ea6684d00363096929c7ef015cabcfaeb6d"
    if compiler is None or cmake is None or not (source / "lib/frame_sync_impl.h").exists():
        pytest.skip("Native boundary tests require CMake, a compiler and scripts/build_phy.sh sources")
    folder = tmp_path_factory.mktemp("sync-native-contract")
    harness = folder / "sync_bounds.cc"
    harness.write_text(NATIVE_HARNESS)
    (folder / "CMakeLists.txt").write_text(NATIVE_CMAKE)
    build = folder / "build"
    subprocess.run(
        [
            cmake,
            "-S",
            str(folder),
            "-B",
            str(build),
            f"-DCMAKE_PREFIX_PATH={sys.prefix}",
            f"-DLORA_SOURCE_DIR={source}",
            "-DCMAKE_BUILD_TYPE=Debug",
            "-DCMAKE_POLICY_VERSION_MINIMUM=3.5",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    subprocess.run(
        [cmake, "--build", str(build)],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return build / "sync_bounds"


@pytest.mark.parametrize("mode", ["forecast", "history", "prefix", "short_input"])
def test_native_synchronizer_respects_exact_input_boundaries(native_harness, mode):
    result = subprocess.run([native_harness, mode], capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.fixture(scope="module")
def phy():
    pytest.importorskip("gnuradio")
    from lorawan_gateway.phy import GNUradioPHY

    return GNUradioPHY()


def decode_small_chunks(samples, profile, chunk_size):
    """Feed less than a symbol at a time, letting the reader run in between."""
    from gnuradio import gr

    from lorawan_gateway.phy import LoRaRx, PacketCollector, finish_graph

    class ChunkSource(gr.sync_block):
        def __init__(self):
            super().__init__("small recorded-IQ chunks", in_sig=None, out_sig=[np.complex64])
            self.position = 0
            self.chunk_count = 0
            self.set_max_noutput_items(chunk_size)

        def work(self, _inputs, outputs):
            if self.position == len(samples):
                return -1
            count = min(chunk_size, len(outputs[0]), len(samples) - self.position)
            outputs[0][:count] = samples[self.position : self.position + count]
            self.position += count
            self.chunk_count += 1
            # A finite vector source can fill its entire buffer before the
            # synchronizer runs, concealing reads beyond available input.
            time.sleep(0.0002)
            return count

    graph = gr.top_block()
    source = ChunkSource()
    receiver = LoRaRx(profile)
    collector = PacketCollector(profile)
    graph.connect(source, receiver, collector)
    graph.start()
    finish_graph(graph, timeout=15)
    assert source.chunk_count > 8
    return collector.packets()


@pytest.mark.parametrize("sf", [7, 8])
@pytest.mark.parametrize("phase", [0, 1, 127, 129, 383, 385, 509])
def test_shifted_preambles_survive_partial_input_chunks(phy, sf, phase):
    from lorawan_gateway.radio import RadioProfile

    profile = RadioProfile(frequency=868_900_000, sf=sf)
    payload = b"chunk boundary\x00\xff"
    waveform = phy.encode(payload, profile)
    symbol_samples = 4 * 2**sf
    offset = 3 * symbol_samples + phase * symbol_samples // 512
    samples = np.concatenate(
        (np.zeros(offset, np.complex64), waveform, np.zeros(4 * symbol_samples, np.complex64))
    )
    assert decode_small_chunks(samples, profile, chunk_size=127) == [payload]
