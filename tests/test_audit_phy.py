"""Packet boundaries and capture continuity under real scheduler conditions.

These tests verify software contracts. A TX/RX loop using the same modem is
not an independent test of interoperability with a Semtech radio.
"""

import binascii
from types import SimpleNamespace

import numpy as np
import pytest

from lorawan_gateway.backends.base import BackendError
from lorawan_gateway.backends.soapy import SoapySource
from lorawan_gateway.config import SDRConfig


@pytest.fixture
def radio_modules():
    gr = pytest.importorskip("gnuradio.gr")
    import pmt
    from gnuradio import blocks, lora_sdr

    return gr, blocks, lora_sdr, pmt


def frame_tag(gr, pmt, offset, length, crc):
    tag = gr.tag_t()
    tag.offset = offset
    tag.key = pmt.intern("frame_info")
    tag.value = pmt.make_dict()
    for key, value in (("pay_len", length), ("crc", int(crc))):
        tag.value = pmt.dict_add(tag.value, pmt.intern(key), pmt.from_long(value))
    return tag


def with_lora_crc(payload):
    # Independent polynomial implementation, applied to the payload prefix.
    # gr-lora_sdr's documented convention XORs the last two bytes afterwards.
    crc = binascii.crc_hqx(payload[:-2], 0) ^ int.from_bytes(payload[-2:], "big")
    return payload + crc.to_bytes(2, "little")


@pytest.mark.radio
def test_finite_graph_reports_wait_failure_without_timeout(radio_modules):
    from lorawan_gateway.phy import finish_graph

    class FailedGraph:
        def wait(self):
            raise RuntimeError("scheduler failed")

        def stop(self):
            pytest.fail("A completed failed wait must not be reported as a timeout")

    with pytest.raises(RuntimeError, match="scheduler failed"):
        finish_graph(FailedGraph(), timeout=1)


@pytest.mark.radio
@pytest.mark.parametrize("has_crc", [False, True])
def test_crc_verifier_preserves_all_back_to_back_binary_frames(radio_modules, has_crc):
    from lorawan_gateway.phy import finish_graph

    gr, blocks, lora_sdr, pmt = radio_modules
    packets = [b"\x00\xff", bytes(range(255)), b"longer\x00\x80\xff", b"end"]
    stream = bytearray()
    tags = []
    for packet in packets:
        tags.append(frame_tag(gr, pmt, len(stream), len(packet), has_crc))
        stream.extend(with_lora_crc(packet) if has_crc else packet)
    graph = gr.top_block()
    source = blocks.vector_source_b(list(stream), False, 1, tags)
    verifier, sink = lora_sdr.crc_verif(0, False), blocks.vector_sink_b()
    graph.connect(source, verifier, sink)
    graph.start()
    finish_graph(graph)
    assert bytes(sink.data()) == b"".join(packets)
    received_tags = sink.tags()
    assert len(received_tags) == len(packets)
    assert [pmt.to_python(tag.value)["pay_len"] for tag in received_tags] == list(map(len, packets))
    if has_crc:
        assert all(pmt.to_python(tag.value)["crc_valid"] for tag in received_tags)


@pytest.mark.radio
def test_crc_verifier_discards_truncated_frame_before_next_start(radio_modules):
    from lorawan_gateway.phy import finish_graph

    gr, blocks, lora_sdr, pmt = radio_modules
    wanted = b"\x80\x00complete\xff"
    stream = b"bad" + with_lora_crc(wanted)
    tags = [frame_tag(gr, pmt, 0, 100, True), frame_tag(gr, pmt, 3, len(wanted), True)]
    graph = gr.top_block()
    source = blocks.vector_source_b(list(stream), False, 1, tags)
    verifier, sink = lora_sdr.crc_verif(0, False), blocks.vector_sink_b()
    graph.connect(source, verifier, sink)
    graph.start()
    finish_graph(graph)
    assert bytes(sink.data()) == wanted
    assert len(sink.tags()) == 1


@pytest.mark.radio
def test_gateway_collector_rejects_missing_or_bad_payload_crc(radio_modules):
    from lorawan_gateway.phy import PacketCollector, finish_graph
    from lorawan_gateway.radio import RadioProfile

    gr, blocks, lora_sdr, pmt = radio_modules
    packets = [b"valid\x00\xff", b"bad-crc", b"no-crc", b"next\x80"]
    stream = bytearray()
    tags = []
    for index, packet in enumerate(packets):
        has_crc = index != 2
        tags.append(frame_tag(gr, pmt, len(stream), len(packet), has_crc))
        encoded = with_lora_crc(packet) if has_crc else packet
        if index == 1:
            encoded = encoded[:-1] + bytes([encoded[-1] ^ 1])
        stream.extend(encoded)
    graph = gr.top_block()
    source = blocks.vector_source_b(list(stream), False, 1, tags)
    verifier, collector = lora_sdr.crc_verif(0, False), PacketCollector(RadioProfile())
    graph.connect(source, verifier, collector)
    graph.start()
    finish_graph(graph)
    assert collector.packets() == [packets[0], packets[-1]]


@pytest.mark.radio
def test_packet_collector_does_not_keep_untagged_bytes(radio_modules):
    from lorawan_gateway.phy import PacketCollector, finish_graph
    from lorawan_gateway.radio import RadioProfile

    gr, blocks, _, _ = radio_modules
    graph = gr.top_block()
    source = blocks.vector_source_b([0] * 100_000, False)
    collector = PacketCollector(RadioProfile(), keep_packets=False)
    graph.connect(source, collector)
    graph.start()
    finish_graph(graph)
    assert not collector.data and not collector.frames and not collector.packets()


@pytest.mark.radio
def test_dewhitening_obeys_small_output_buffers(radio_modules):
    from lorawan_gateway.phy import finish_graph

    gr, blocks, lora_sdr, pmt = radio_modules
    graph = gr.top_block()
    tag = frame_tag(gr, pmt, 0, 255, False)
    source = blocks.vector_source_b([0] * 510, False, 1, [tag])
    dewhitener, sink = lora_sdr.dewhitening(), blocks.vector_sink_b()
    dewhitener.set_max_noutput_items(1)
    graph.connect(source, dewhitener, sink)
    graph.start()
    finish_graph(graph)
    assert len(sink.data()) == 255
    assert len(sink.tags()) == 1


@pytest.mark.radio
@pytest.mark.parametrize("downlink", [False, True])
def test_continuous_receiver_handles_binary_frames_of_different_lengths(radio_modules, downlink):
    from lorawan_gateway.phy import GNUradioPHY
    from lorawan_gateway.radio import RadioProfile

    phy = GNUradioPHY()
    profile = RadioProfile(downlink=downlink)
    packets = [b"\x00\xff", bytes(range(255)), b"next\x00\x80", b"last"]
    iq = np.concatenate([phy.encode(payload, profile) for payload in packets])
    assert phy.decode(iq, profile) == packets


@pytest.mark.radio
def test_invalid_tx_messages_do_not_reach_native_modem(radio_modules, caplog):
    from lorawan_gateway.phy import HexPacketInput
    from lorawan_gateway.radio import RadioProfile

    _, _, _, pmt = radio_modules
    inlet = HexPacketInput(RadioProfile())
    for message in (
        pmt.from_long(3),
        pmt.intern(""),
        pmt.intern("00"),
        pmt.intern("0xFF"),
        pmt.intern("000"),
        pmt.intern("ff" * 256),
    ):
        inlet.handle_message(message)
    assert len(caplog.records) == 6


@pytest.mark.radio
def test_python_tx_rejects_unsupported_short_crc_payload(radio_modules):
    from lorawan_gateway.phy import GNUradioPHY
    from lorawan_gateway.radio import RadioProfile

    phy = GNUradioPHY()
    with pytest.raises(ValueError, match="at least two"):
        phy.encode(b"x", RadioProfile())
    profile = RadioProfile(downlink=True)
    assert phy.decode(phy.encode(b"\xff", profile), profile) == [b"\xff"]


class FragmentedCaptureDevice:
    """A driver that returns four samples per read with scripted clock tags."""

    def __init__(self, mode):
        self.mode = mode
        self.offset = 0
        self.closed = self.stopped = False

    def getNumChannels(self, direction):
        return 1

    def setSampleRate(self, *args):
        pass

    def setFrequency(self, *args):
        pass

    def getSampleRate(self, *args):
        return 8e6

    def getFrequency(self, *args):
        return 433920000

    def setupStream(self, *args):
        return object()

    def activateStream(self, *args):
        return 0

    def deactivateStream(self, *args):
        self.stopped = True

    def closeStream(self, *args):
        self.closed = True

    def readStream(self, stream, buffers, count, **kwargs):
        count = min(count, 4)
        buffers[0][:count] = 1 + 2j
        time_ns = 1000 + self.offset * 125
        flags = 1
        if self.mode.startswith("late") and self.offset == 0:
            flags = 0
        if self.mode.endswith("gap") and self.offset >= 8:
            time_ns += 125  # Exactly one lost sample must invalidate the recording.
        if self.mode == "early_end":
            flags |= 2
        self.offset += count
        return SimpleNamespace(ret=count, flags=flags, timeNs=time_ns)


@pytest.mark.parametrize("mode", ["gap", "late_gap", "late_valid", "early_end"])
def test_capture_detects_gaps_even_when_initial_read_is_untimed(monkeypatch, mode):
    from lorawan_gateway.backends import soapy

    device = FragmentedCaptureDevice(mode)
    api = SimpleNamespace(
        Device=lambda args: device,
        SOAPY_SDR_RX=0,
        SOAPY_SDR_CF32="CF32",
        SOAPY_SDR_HAS_TIME=1,
        SOAPY_SDR_END_BURST=2,
    )
    monkeypatch.setattr(soapy, "soapy_module", lambda: api)
    source = SoapySource(SDRConfig(device_args={"driver": "test"}))
    if mode == "late_valid":
        recording = source.capture(12)
        assert recording.start_time_ns is None
        assert len(recording.samples) == 12
    else:
        with pytest.raises(BackendError, match="recording discarded"):
            source.capture(12)
    assert device.closed and device.stopped
