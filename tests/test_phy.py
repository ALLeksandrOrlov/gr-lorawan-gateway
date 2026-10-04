import numpy as np
import pytest

from lorawan_gateway.backends.iq import IQCapture
from lorawan_gateway.beacon import encode_beacon
from lorawan_gateway.phy import GNUradioPHY
from lorawan_gateway.radio import BEACON, EU433_CHANNELS, RadioProfile
from lorawan_gateway.simulation import run_demo

pytestmark = pytest.mark.radio


@pytest.mark.parametrize("sf", range(7, 13))
@pytest.mark.parametrize("downlink", [False, True])
def test_binary_radio_roundtrip(sf, downlink):
    phy = GNUradioPHY()
    profile = RadioProfile(sf=sf, downlink=downlink)
    payload = bytes([0, 255, 128, 0, 44, 10, 13]) + bytes(range(30))
    iq = phy.encode(payload, profile)
    assert iq.dtype == np.complex64 and np.any(iq)
    assert phy.decode(iq, profile) == [payload]
    # Exclude simulator-only tail padding from measured on-air duration.
    actual_samples = len(iq) - 20 * 2**sf * 4
    assert actual_samples / profile.sample_rate == pytest.approx(profile.airtime(len(payload)))


def test_actual_beacon_waveform():
    phy = GNUradioPHY()
    payload = encode_beacon(128)
    iq = phy.encode(payload, BEACON)
    assert phy.decode(iq, BEACON) == [payload]
    assert (len(iq) - 20 * 2**9 * 4) / 500000 == pytest.approx(BEACON.airtime(17))


def test_noise_and_frequency_offset():
    phy = GNUradioPHY()
    profile = RadioProfile()
    payload = b"channel impairments\x00\xff"
    iq = phy.encode(payload, profile)
    assert phy.decode(iq, profile, noise_voltage=0.15, frequency_offset_hz=500, seed=42) == [payload]
    assert phy.decode(np.zeros_like(iq), profile) == []


def test_all_three_classes_through_iq():
    result = run_demo()
    assert result["status"] == "passed"
    assert [d["class"] for d in result["devices"]] == ["A", "B", "C"]
    assert result["gateway_uplinks"] == 8
    assert all(d["joined"] for d in result["devices"])


def test_simultaneous_three_channel_gateway_without_tx_hints():
    phy = GNUradioPHY()
    signals = []
    expected = set()
    for index, sf in enumerate([7, 9, 12]):
        profile = RadioProfile(frequency=EU433_CHANNELS[index], sf=sf)
        payload = f"concurrent-{sf}".encode() + b"\x00\xff"
        signals.append(phy.wideband(phy.encode(payload, profile), profile.frequency))
        expected.add((payload, profile))
    combined = np.zeros(max(map(len, signals)), dtype=np.complex64)
    for signal in signals:
        combined[: len(signal)] += signal
    actual = phy.decode_gateway(combined, noise_voltage=0.1, frequency_offset_hz=250, seed=7)
    assert set(actual) == expected


def test_recording_resampled_to_common_gateway_input(tmp_path):
    from gnuradio import blocks, filter, gr

    from lorawan_gateway.phy import WIDEBAND_CENTER, finish_graph

    phy = GNUradioPHY()
    profile = RadioProfile()
    payload = b"from-an-independent-IQ-source\x00\xff"
    wideband = phy.wideband(phy.encode(payload, profile), profile.frequency)
    graph = gr.top_block()
    source = blocks.vector_source_c(wideband.tolist(), False)
    interpolate = filter.rational_resampler_ccc(interpolation=4, decimation=1)
    sink = blocks.vector_sink_c()
    graph.connect(source, interpolate, sink)
    graph.start()
    finish_graph(graph)
    path = tmp_path / "8msps.npz"
    IQCapture(np.asarray(sink.data(), dtype=np.complex64), 8e6, WIDEBAND_CENTER).save(path)
    assert phy.decode_capture(IQCapture.load(path)) == [(payload, profile)]
