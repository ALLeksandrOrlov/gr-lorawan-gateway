"""Actual GNU Radio PHY, shared by simulation and future hardware adapters.

LoRaTx accepts hexadecimal PMT symbols (binary-safe) and emits complex IQ.
LoRaRx accepts complex IQ and emits decoded bytes with frame_info/CRC tags.
Only the lab runner starts/stops flowgraphs per burst; the blocks themselves
can be attached to a continuous SDR source/sink without changing their DSP.
"""

import threading
from collections import deque

import numpy as np
import pmt
from gnuradio import blocks, channels, filter, gr, lora_sdr
from gnuradio.filter import firdes

from .radio import EU433_CHANNELS, RadioProfile


class LoRaTx(gr.hier_block2):
    def __init__(self, profile: RadioProfile):
        super().__init__("LoRa TX", gr.io_signature(0, 0, 0), gr.io_signature(1, 1, gr.sizeof_gr_complex))
        self.message_port_register_hier_in("in")
        self.whitening = lora_sdr.whitening(True, False, ",", "packet_len")
        self.chain = [
            self.whitening,
            lora_sdr.header(profile.beacon, profile.crc, 1),
            lora_sdr.add_crc(profile.crc),
            lora_sdr.hamming_enc(1, profile.sf),
            lora_sdr.interleaver(1, profile.sf, 2, profile.bandwidth),
            lora_sdr.gray_demap(profile.sf),
            lora_sdr.modulate(
                profile.sf,
                profile.sample_rate,
                profile.bandwidth,
                [0x34],
                20 * (2**profile.sf) * 4,
                profile.preamble,
            ),
        ]
        self.msg_connect((self, "in"), (self.whitening, "msg"))
        self.connect(*self.chain)
        self.polarity = blocks.conjugate_cc() if profile.inverted else blocks.multiply_const_cc(1.0)
        self.connect(self.chain[-1], self.polarity, self)


class LoRaRx(gr.hier_block2):
    def __init__(self, profile: RadioProfile):
        super().__init__(
            "LoRa RX", gr.io_signature(1, 1, gr.sizeof_gr_complex), gr.io_signature(1, 1, gr.sizeof_char)
        )
        self.polarity = blocks.conjugate_cc() if profile.inverted else blocks.multiply_const_cc(1.0)
        self.polarity.set_min_output_buffer(16 * 2**profile.sf)
        self.sync = lora_sdr.frame_sync(
            profile.frequency, profile.bandwidth, profile.sf, profile.beacon, [0x34], 4, profile.preamble
        )
        self.header = lora_sdr.header_decoder(
            profile.beacon, 1, 17 if profile.beacon else 255, profile.crc, 2, False
        )
        self.chain = [
            self.sync,
            lora_sdr.fft_demod(False, True),
            lora_sdr.gray_mapping(False),
            lora_sdr.deinterleaver(False),
            lora_sdr.hamming_dec(False),
            self.header,
            lora_sdr.dewhitening(),
            lora_sdr.crc_verif(0, False),
        ]
        self.msg_connect((self.header, "frame_info"), (self.sync, "frame_info"))
        self.connect(self, self.polarity, *self.chain, self)


class BurstCollector(gr.sync_block):
    def __init__(self):
        super().__init__("IQ burst collector", in_sig=[np.complex64], out_sig=None)
        self.done = threading.Event()
        self.parts = []
        self.length = None
        self.count = 0

    def work(self, inputs, outputs):
        data = inputs[0]
        for tag in self.get_tags_in_window(0, 0, len(data), pmt.intern("frame_len")):
            self.length = int(pmt.to_long(tag.value))
        self.parts.append(data.copy())
        self.count += len(data)
        if self.length is not None and self.count >= self.length:
            self.done.set()
        return len(data)


class PacketCollector(gr.sync_block):
    def __init__(self, profile, keep_packets=True):
        super().__init__("binary packet collector", in_sig=[np.uint8], out_sig=None)
        self.data = bytearray()
        self.frames = deque()
        self.base = 0
        self.decoded = []
        self.profile = profile
        self.keep_packets = keep_packets
        self.message_port_register_out(pmt.intern("out"))

    def work(self, inputs, outputs):
        data = inputs[0]
        for tag in self.get_tags_in_window(0, 0, len(data), pmt.intern("frame_info")):
            info = tag.value
            length = pmt.to_long(pmt.dict_ref(info, pmt.intern("pay_len"), pmt.from_long(0)))
            has_crc = pmt.to_long(pmt.dict_ref(info, pmt.intern("crc"), pmt.from_long(0)))
            valid = pmt.to_bool(pmt.dict_ref(info, pmt.intern("crc_valid"), pmt.PMT_F))
            acceptable = (not has_crc or valid) and (not self.profile.crc or bool(has_crc))
            self.frames.append((int(tag.offset), int(length), acceptable))
        self.data.extend(data.tobytes())
        while self.frames:
            start, length, valid = self.frames[0]
            end = start + length
            if end > self.base + len(self.data):
                break
            self.frames.popleft()
            packet = bytes(self.data[start - self.base : end - self.base])
            if valid and length > 0:
                if self.keep_packets:
                    self.decoded.append(packet)
                meta = pmt.make_dict()
                for key, value in [
                    ("frequency", self.profile.frequency),
                    ("sf", self.profile.sf),
                    ("bandwidth", self.profile.bandwidth),
                ]:
                    meta = pmt.dict_add(meta, pmt.intern(key), pmt.from_long(value))
                self.message_port_pub(
                    pmt.intern("out"), pmt.cons(meta, pmt.init_u8vector(len(packet), list(packet)))
                )
            del self.data[: end - self.base]
            self.base = end
        return len(data)

    def packets(self):
        return self.decoded


WIDEBAND_RATE = 2_000_000
WIDEBAND_CENTER = 433_920_000


class GatewayReceiver(gr.hier_block2):
    """Continuous wideband IQ -> binary PDUs; same block for lab or SDR.

    No transmit-side packet, frequency or SF hints are accepted. Each channel
    is filtered/decimated and searched by the configured SF receiver bank.
    The upstream decoder does not expose absolute RF timestamps; the eventual
    live backend must add sample-clock timestamp support before timed downlinks.
    """

    def __init__(
        self,
        frequencies=EU433_CHANNELS,
        spreading_factors=range(7, 13),
        *,
        keep_packets=False,
        center_frequency=WIDEBAND_CENTER,
    ):
        super().__init__(
            "LoRa gateway receiver", gr.io_signature(1, 1, gr.sizeof_gr_complex), gr.io_signature(0, 0, 0)
        )
        self.message_port_register_hier_out("out")
        self.receivers = []
        self.filters = []
        taps = firdes.low_pass(1.0, WIDEBAND_RATE, 70_000, 25_000)
        spreading_factors = tuple(spreading_factors)
        for frequency in frequencies:
            if abs(frequency - center_frequency) + 100_000 >= WIDEBAND_RATE / 2:
                raise ValueError("Channel is outside the configured wideband input")
            channel_filter = filter.freq_xlating_fir_filter_ccc(
                4, taps, frequency - center_frequency, WIDEBAND_RATE
            )
            channel_filter.set_min_output_buffer(65536)
            self.filters.append(channel_filter)
            self.connect(self, channel_filter)
            for sf in spreading_factors:
                profile = RadioProfile(frequency=frequency, sf=sf)
                rx, sink = LoRaRx(profile), PacketCollector(profile, keep_packets)
                self.connect(channel_filter, rx, sink)
                self.msg_connect((sink, "out"), (self, "out"))
                self.receivers.append((profile, rx, sink))

    def packets(self):
        return [(packet, profile) for profile, _, sink in self.receivers for packet in sink.packets()]


def finish_graph(graph, timeout=15):
    finished = threading.Event()
    waiter = threading.Thread(target=lambda: (graph.wait(), finished.set()), daemon=True)
    waiter.start()
    if not finished.wait(timeout):
        graph.stop()
        waiter.join()
        raise TimeoutError("GNU Radio flowgraph did not finish")


class GNUradioPHY:
    """Finite-IQ runner using the same public LoRaTx/LoRaRx as a live adapter."""

    def encode(self, payload: bytes, profile: RadioProfile) -> np.ndarray:
        profile.airtime(len(payload))
        graph = gr.top_block("encode LoRa burst")
        tx, sink = LoRaTx(profile), BurstCollector()
        graph.connect(tx, sink)
        graph.start()
        try:
            tx.whitening.to_basic_block()._post(pmt.intern("msg"), pmt.intern(payload.hex()))
            if not sink.done.wait(15):
                raise TimeoutError("GNU Radio transmitter did not finish a burst")
        finally:
            graph.stop()
            graph.wait()
        return np.concatenate(sink.parts)[: sink.length]

    def decode(
        self, iq: np.ndarray, profile: RadioProfile, noise_voltage=0.0, frequency_offset_hz=0.0, seed=1
    ) -> list[bytes]:
        if noise_voltage < 0:
            raise ValueError("Noise voltage cannot be negative")
        graph = gr.top_block("decode LoRa burst")
        # Silence allows synchronizer startup and flushing; all channel tags are removed.
        pad = np.zeros(20 * 2**profile.sf * 4, dtype=np.complex64)
        source = blocks.vector_source_c(np.concatenate([pad, iq, pad]).tolist(), False)
        channel = channels.channel_model(
            noise_voltage, frequency_offset_hz / profile.sample_rate, 1.0, [1 + 0j], seed, True
        )
        source.set_min_output_buffer(16 * 2**profile.sf)
        channel.set_min_output_buffer(16 * 2**profile.sf)
        rx, sink = LoRaRx(profile), PacketCollector(profile)
        graph.connect(source, channel, rx, sink)
        graph.start()
        finish_graph(graph)
        return sink.packets()

    def wideband(self, iq, frequency):
        """Lab RF upconverter: 500 ksps channel IQ -> 2 Msps gateway input."""
        graph = gr.top_block("virtual RF upconverter")
        source = blocks.vector_source_c(iq.tolist(), False)
        interpolate = filter.rational_resampler_ccc(interpolation=4, decimation=1)
        shift = blocks.rotator_cc(2 * np.pi * (frequency - WIDEBAND_CENTER) / WIDEBAND_RATE)
        sink = blocks.vector_sink_c()
        graph.connect(source, interpolate, shift, sink)
        graph.start()
        finish_graph(graph)
        return np.asarray(sink.data(), dtype=np.complex64)

    def decode_gateway(
        self,
        iq,
        *,
        noise_voltage=0.0,
        frequency_offset_hz=0.0,
        seed=1,
        frequencies=EU433_CHANNELS,
        spreading_factors=range(7, 13),
        center_frequency=WIDEBAND_CENTER,
    ):
        if noise_voltage < 0:
            raise ValueError("Noise voltage cannot be negative")
        graph = gr.top_block("virtual wideband gateway")
        pad = np.zeros(20 * 2**12 * 16, dtype=np.complex64)
        source = blocks.vector_source_c(np.concatenate([pad, iq, pad]).tolist(), False)
        channel = channels.channel_model(
            noise_voltage, frequency_offset_hz / WIDEBAND_RATE, 1.0, [1 + 0j], seed, True
        )
        receiver = GatewayReceiver(
            frequencies, spreading_factors, keep_packets=True, center_frequency=center_frequency
        )
        graph.connect(source, channel, receiver)
        graph.start()
        finish_graph(graph, 30)
        return receiver.packets()

    def decode_capture(self, capture):
        """Normalize an SDR/file capture and use the unmodified receiver bank."""
        ratio = capture.sample_rate / WIDEBAND_RATE
        if ratio < 1 or ratio > 32 or abs(ratio - round(ratio)) > 1e-9:
            raise ValueError("Capture rate must be an integer multiple of 2 Msps, up to 64 Msps")
        iq = capture.samples
        if round(ratio) != 1:
            graph = gr.top_block("normalize captured IQ")
            source = blocks.vector_source_c(iq.tolist(), False)
            resample = filter.rational_resampler_ccc(interpolation=1, decimation=round(ratio))
            sink = blocks.vector_sink_c()
            graph.connect(source, resample, sink)
            graph.start()
            finish_graph(graph)
            iq = np.asarray(sink.data(), dtype=np.complex64)
        return self.decode_gateway(iq, center_frequency=capture.center_frequency)
