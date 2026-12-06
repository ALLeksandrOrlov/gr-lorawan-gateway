"""Sample-clock timing uses receiver synchronization, not packet callback time."""

import numpy as np
import pytest

pytestmark = pytest.mark.radio


@pytest.mark.parametrize("frequency_offset_hz", [0, 125_000])
def test_channel_effects_preserve_recorded_sample_count_and_origin(frequency_offset_hz):
    pytest.importorskip("gnuradio")
    from gnuradio import blocks, gr

    from lorawan_gateway.phy import connect_channel_effects, finish_graph

    sample_rate = 2_000_000
    # Distinct nonzero ends expose either a dropped prefix or truncated tail.
    samples = (np.arange(128) + 1 + 1j * np.arange(128)[::-1]).astype(np.complex64)
    graph = gr.top_block()
    source = blocks.vector_source_c(samples.tolist(), False)
    sink = blocks.vector_sink_c()
    connect_channel_effects(graph, source, sink, sample_rate, 0, frequency_offset_hz, 1)
    graph.start()
    finish_graph(graph)
    received = np.asarray(sink.data())
    expected = samples * np.exp(2j * np.pi * frequency_offset_hz * np.arange(len(samples)) / sample_rate)
    assert len(received) == len(samples)
    np.testing.assert_allclose(received, expected, rtol=1e-5, atol=1e-5)


@pytest.fixture
def phy():
    pytest.importorskip("gnuradio")
    from lorawan_gateway.phy import GNUradioPHY

    return GNUradioPHY()


def recording(phy, payload, profile, rate, *, offset, center=869_000_000):
    """Place a known waveform without an interpolator's hidden time advance.

    Holding each 500 ksps sample introduces high-frequency images. The receiver
    channel filter removes those images; the maximum hold interval sets the
    tolerance for the interpolated RF boundary in the tests below.
    """
    from lorawan_gateway.backends.iq import IQCapture

    samples = np.repeat(phy.encode(payload, profile), rate // profile.sample_rate)
    samples *= np.exp(2j * np.pi * (profile.frequency - center) * np.arange(len(samples)) / rate)
    iq = np.concatenate((np.zeros(offset, np.complex64), samples, np.zeros(4096, np.complex64)))
    return IQCapture(iq.astype(np.complex64), rate, center)


@pytest.mark.parametrize("sf", range(7, 13))
def test_receiver_timing_follows_known_rf_position_at_each_sf(phy, sf):
    from lorawan_gateway.radio import RadioProfile

    payload = b"measured\x00\xff"
    profile = RadioProfile(frequency=868_900_000, sf=sf)
    offset = 20_003 + 17 * sf
    capture = recording(phy, payload, profile, 2_000_000, offset=offset)
    frames = phy.decode_capture(
        capture, frequencies=[profile.frequency], spreading_factors=[sf], with_timing=True
    )
    assert len(frames) == 1 and frames[0].payload == payload
    frame = frames[0]
    assert frame.sample_rate == capture.sample_rate
    assert frame.start_sample == pytest.approx(offset, abs=8)
    expected_end = offset + profile.airtime(len(payload)) * capture.sample_rate
    assert frame.end_sample == pytest.approx(expected_end, abs=8)


def test_capture_timing_is_in_original_eight_msps_sample_clock(phy):
    from lorawan_gateway.radio import RadioProfile

    payload = b"eight-msps\x80\x00"
    profile = RadioProfile(frequency=869_100_000, sf=9)
    offset = 91_007
    capture = recording(phy, payload, profile, 8_000_000, offset=offset)
    (frame,) = phy.decode_capture(
        capture, frequencies=[profile.frequency], spreading_factors=[9], with_timing=True
    )
    assert frame.payload == payload and frame.sample_rate == 8_000_000
    assert frame.start_sample == pytest.approx(offset, abs=32)
    expected_end = offset + profile.airtime(len(payload)) * capture.sample_rate
    assert frame.end_sample == pytest.approx(expected_end, abs=32)


def test_gateway_live_pdu_and_recorded_capture_use_same_time_origin(phy):
    import pmt
    from gnuradio import blocks, gr

    from lorawan_gateway.phy import GatewayReceiver, finish_graph
    from lorawan_gateway.radio import RadioProfile

    profile = RadioProfile(frequency=868_900_000, sf=7)
    payload = b"live-origin\x00\xff"
    capture = recording(phy, payload, profile, 2_000_000, offset=22_019)
    (expected,) = phy.decode_capture(
        capture, frequencies=[profile.frequency], spreading_factors=[7], with_timing=True
    )
    graph = gr.top_block()
    source = blocks.vector_source_c(capture.samples.tolist(), False)
    receiver = GatewayReceiver([profile.frequency], [7], center_frequency=capture.center_frequency)
    sink = blocks.message_debug()
    graph.connect(source, receiver)
    graph.msg_connect((receiver, "out"), (sink, "store"))
    graph.start()
    finish_graph(graph)
    assert sink.num_messages() == 1
    message = sink.get_message(0)
    meta = pmt.to_python(pmt.car(message))
    assert bytes(pmt.u8vector_elements(pmt.cdr(message))) == payload
    assert meta["rx_sample_rate"] == 2_000_000
    assert meta["rx_start_sample"] == pytest.approx(expected.start_sample, abs=4)
    assert meta["rx_end_sample"] == pytest.approx(expected.end_sample, abs=4)


def test_timing_distinguishes_repeated_identical_payloads_and_frequency_offset(phy):
    from lorawan_gateway.radio import RadioProfile

    payload = b"identical\x00\xff"
    profile = RadioProfile(frequency=868_900_000, sf=7)
    first = recording(phy, payload, profile, 2_000_000, offset=12_011)
    second = recording(phy, payload, profile, 2_000_000, offset=12_011)
    iq = np.concatenate((first.samples, second.samples))
    frames = phy.decode_gateway(
        iq,
        frequencies=[profile.frequency],
        spreading_factors=[7],
        center_frequency=869_000_000,
        with_timing=True,
        frequency_offset_hz=500,
    )
    assert len(frames) == 2 and all(f.payload == payload for f in frames)
    # Near a half-bin CFO the synchronizer can choose an adjacent chip boundary
    # while still decoding correctly. This checks the measured 16 us envelope;
    # it does not turn the estimate into a one-sample hardware timestamp.
    assert frames[0].start_sample == pytest.approx(12_011, abs=32)
    assert frames[1].start_sample == pytest.approx(12_011 + len(first.samples), abs=32)
