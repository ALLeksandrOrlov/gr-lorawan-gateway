"""GNU Radio PHY shared by simulation, capture replay and live hardware.

LoRaTx accepts hexadecimal PMT symbols (binary-safe) and emits complex IQ.
LoRaRx accepts complex IQ and emits decoded bytes with frame_info/CRC tags.
Only the lab runner starts/stops flowgraphs per burst; the blocks themselves
can be attached to a continuous SDR source/sink without changing their DSP.
"""

import logging
import string
import threading
from collections import deque
from dataclasses import dataclass, replace
from numbers import Real

import numpy as np
import pmt
from gnuradio import analog, blocks, filter, gr, lora_sdr

from .radio import EU433_CHANNELS, RadioProfile

CODING_RATE = 1  # gr-lora_sdr encodes CR4/5 as the denominator increment.
LDRO_AUTO = 2  # Enable low-data-rate optimization when a symbol lasts >= 16 ms.
PUBLIC_SYNC_WORD = 0x34


def connect_channel_effects(graph, source, sink, sample_rate, noise_voltage, frequency_offset_hz, seed):
    """Apply only requested impairments, preserving the input sample clock.

    Frequency rotation and additive noise do not need a timing resampler.
    In particular, replay without impairments must pass the recorded samples
    unchanged, so its receiver sees the same signal as the live SDR path.
    """
    tail = source
    if frequency_offset_hz:
        rotation = blocks.rotator_cc(2 * np.pi * frequency_offset_hz / sample_rate)
        graph.connect(tail, rotation)
        tail = rotation
    if noise_voltage:
        noise = analog.noise_source_c(analog.GR_GAUSSIAN, noise_voltage, seed)
        addition = blocks.add_cc()
        graph.connect(tail, (addition, 0))
        graph.connect(noise, (addition, 1))
        tail = addition
    graph.connect(tail, sink)


@dataclass(frozen=True)
class DecodedFrame:
    """Decoded bytes and estimated RF boundaries in the input sample clock.

    Start uses the detected payload boundary and the configured preamble length;
    the exclusive end follows the last consumed on-air symbol. Synchronizer estimation
    error remains, especially near a fractional CFO ambiguity. These indices do not
    establish UTC or host-monotonic time; an SDR adapter must provide a real
    sample-clock anchor and its uncertainty before scheduling a response.
    """

    payload: bytes
    profile: RadioProfile
    start_sample: float | None
    end_sample: float | None
    sample_rate: float

    @property
    def end_seconds(self):
        return None if self.end_sample is None else self.end_sample / self.sample_rate


def validate_tx_payload(payload: bytes, profile: RadioProfile) -> None:
    """Check the packet before passing it to native GNU Radio blocks.

    The pinned gr-lora_sdr CRC implementation requires at least two bytes.
    This restriction is below the minimum size of any LoRaWAN uplink.
    """
    if not isinstance(payload, bytes):
        raise TypeError("LoRa payload must be bytes")
    profile.airtime(len(payload))
    if profile.crc and len(payload) < 2:
        raise ValueError("The LoRa PHY with payload CRC requires at least two bytes")


class HexPacketInput(gr.basic_block):
    """Validate asynchronous GRC messages without stopping the scheduler."""

    def __init__(self, profile):
        super().__init__("LoRa hexadecimal packet input", in_sig=None, out_sig=None)
        self.profile = profile
        self.message_port_register_in(pmt.intern("in"))
        self.message_port_register_out(pmt.intern("out"))
        self.set_msg_handler(pmt.intern("in"), self.handle_message)

    def handle_message(self, message):
        try:
            if not pmt.is_symbol(message):
                raise ValueError("TX input must be a PMT symbol containing hexadecimal bytes")
            text = pmt.symbol_to_string(message)
            if len(text) % 2 or any(char not in string.hexdigits for char in text):
                raise ValueError("TX input must contain complete hexadecimal byte pairs")
            validate_tx_payload(bytes.fromhex(text), self.profile)
        except (TypeError, ValueError) as exc:
            logging.getLogger(__name__).warning("Discarding invalid LoRa TX message: %s", exc)
            return
        self.message_port_pub(pmt.intern("out"), message)


class LoRaTx(gr.hier_block2):
    """Encode validated packet messages as LoRa IQ bursts at 500 ksps."""

    def __init__(self, profile: RadioProfile):
        super().__init__("LoRa TX", gr.io_signature(0, 0, 0), gr.io_signature(1, 1, gr.sizeof_gr_complex))
        self.message_port_register_hier_in("in")
        self.profile = profile
        self.packet_input = HexPacketInput(profile)
        self.whitening = lora_sdr.whitening(True, False, ",", "packet_len")
        self.chain = [
            self.whitening,
            lora_sdr.header(profile.beacon, profile.crc, CODING_RATE),
            lora_sdr.add_crc(profile.crc),
            lora_sdr.hamming_enc(CODING_RATE, profile.sf),
            lora_sdr.interleaver(CODING_RATE, profile.sf, LDRO_AUTO, profile.bandwidth),
            lora_sdr.gray_demap(profile.sf),
            lora_sdr.modulate(
                profile.sf,
                profile.sample_rate,
                profile.bandwidth,
                [PUBLIC_SYNC_WORD],
                20 * (2**profile.sf) * 4,
                profile.preamble,
            ),
        ]
        self.msg_connect((self, "in"), (self.packet_input, "in"))
        self.msg_connect((self.packet_input, "out"), (self.whitening, "msg"))
        self.connect(*self.chain)
        self.polarity = blocks.conjugate_cc() if profile.inverted else blocks.multiply_const_cc(1.0)
        self.connect(self.chain[-1], self.polarity, self)

    def submit(self, payload: bytes) -> None:
        """Queue a binary packet, reporting invalid input to the Python caller."""
        validate_tx_payload(payload, self.profile)
        self.whitening.to_basic_block()._post(pmt.intern("msg"), pmt.intern(payload.hex()))


def LoRaRx(profile: RadioProfile):
    """Construct the receiver generated from the canonical GRC hierarchy."""
    from .grc.generated import receiver_class

    receiver = receiver_class()(profile=profile)
    receiver.has_sample_timing = True
    return receiver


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
    """Assemble tagged byte frames and publish CRC-accepted binary PDUs.

    Only an incomplete frame is retained between scheduler calls. Untagged
    bytes cannot grow the collector indefinitely in a continuous flowgraph.
    """

    def __init__(
        self,
        profile,
        keep_packets=True,
        *,
        sample_scale=1,
        sample_offset=0,
        sample_rate=None,
        collect_timing=False,
    ):
        super().__init__("binary packet collector", in_sig=[np.uint8], out_sig=None)
        self.data = bytearray()
        self.frames = deque()
        self.base = 0
        self.decoded = []
        self.profile = profile
        self.keep_packets = keep_packets
        self.records = []
        self.sample_scale = sample_scale
        self.sample_offset = sample_offset
        self.sample_rate = sample_rate or profile.sample_rate
        self.collect_timing = collect_timing
        self._timing = {}
        self._pending = {}
        self._discarded = deque(maxlen=64)
        self._lock = threading.Lock()
        self.diagnostics = dict(accepted=0, rejected=0, truncated=0, timing_evicted=0, pending_evicted=0)
        self.message_port_register_in(pmt.intern("timing"))
        self.set_msg_handler(pmt.intern("timing"), self._handle_timing)
        self.message_port_register_out(pmt.intern("out"))

    def _handle_timing(self, message):
        if not self.collect_timing:
            return
        timing = pmt.to_python(message)
        frame_id = timing["rx_frame_id"]
        with self._lock:
            if frame_id in self._discarded:
                return
            if frame_id in self._pending:
                self._publish(self._pending.pop(frame_id), timing)
            else:
                self._timing[frame_id] = timing
                # Bad-CRC frames and stopped flowgraphs must not leak metadata.
                while len(self._timing) > 64:
                    self.diagnostics["timing_evicted"] += 1
                    del self._timing[next(iter(self._timing))]

    def _publish(self, packet, timing=None):
        meta = pmt.make_dict()
        for key, value in (
            ("frequency", self.profile.frequency),
            ("sf", self.profile.sf),
            ("bandwidth", self.profile.bandwidth),
        ):
            meta = pmt.dict_add(meta, pmt.intern(key), pmt.from_long(value))
        start = end = None
        if timing is not None:
            start = timing["rx_start_sample"] * self.sample_scale + self.sample_offset
            end = timing["rx_end_sample"] * self.sample_scale + self.sample_offset
            for key, value in (
                ("rx_start_sample", start),
                ("rx_end_sample", end),
                ("rx_sample_rate", self.sample_rate),
            ):
                meta = pmt.dict_add(meta, pmt.intern(key), pmt.from_double(value))
        if self.keep_packets:
            self.records.append(DecodedFrame(packet, self.profile, start, end, self.sample_rate))
        self.message_port_pub(pmt.intern("out"), pmt.cons(meta, pmt.init_u8vector(len(packet), list(packet))))

    def _accept(self, packet, frame_id):
        with self._lock:
            self.diagnostics["accepted"] += 1
            if self.keep_packets:
                self.decoded.append(packet)
            if frame_id is None:
                self._publish(packet)
            elif frame_id in self._timing:
                self._publish(packet, self._timing.pop(frame_id))
            else:
                self._pending[frame_id] = packet
                while len(self._pending) > 64:
                    self.diagnostics["pending_evicted"] += 1
                    del self._pending[next(iter(self._pending))]

    def work(self, inputs, outputs):
        data = inputs[0]
        for tag in self.get_tags_in_window(0, 0, len(data), pmt.intern("frame_info")):
            info = tag.value
            length = pmt.to_long(pmt.dict_ref(info, pmt.intern("pay_len"), pmt.from_long(0)))
            has_crc = pmt.to_long(pmt.dict_ref(info, pmt.intern("crc"), pmt.from_long(0)))
            valid = pmt.to_bool(pmt.dict_ref(info, pmt.intern("crc_valid"), pmt.PMT_F))
            acceptable = (not has_crc or valid) and (not self.profile.crc or bool(has_crc))
            frame_id = pmt.to_python(pmt.dict_ref(info, pmt.intern("rx_frame_id"), pmt.PMT_NIL))
            if not self.collect_timing:
                frame_id = None
            if 1 <= length <= 255:
                self.frames.append((int(tag.offset), int(length), acceptable, frame_id))
        self.data.extend(data.tobytes())
        while self.frames:
            start, length, valid, frame_id = self.frames[0]
            end = start + length
            if len(self.frames) > 1 and self.frames[1][0] < end:
                # A new start tag abandons a truncated frame, never merges it.
                self.frames.popleft()
                self.diagnostics["truncated"] += 1
                continue
            if end > self.base + len(self.data):
                break
            self.frames.popleft()
            packet = bytes(self.data[start - self.base : end - self.base])
            if valid and length > 0:
                self._accept(packet, frame_id)
            else:
                self.diagnostics["rejected"] += 1
                if frame_id is not None:
                    with self._lock:
                        self._discarded.append(frame_id)
                        self._timing.pop(frame_id, None)
            del self.data[: end - self.base]
            self.base = end
        # Keep only bytes belonging to a pending frame. Noise or malformed
        # upstream output has no packet boundary and is not useful to retain.
        retain_from = self.frames[0][0] if self.frames else self.base + len(self.data)
        del self.data[: retain_from - self.base]
        self.base = retain_from
        return len(data)

    def packets(self):
        return self.decoded


WIDEBAND_RATE = 2_000_000
WIDEBAND_CENTER = 433_920_000


def GatewayReceiver(
    frequencies=EU433_CHANNELS,
    spreading_factors=range(7, 13),
    *,
    keep_packets=False,
    center_frequency=WIDEBAND_CENTER,
):
    """Create the GRC-generated bank and expose its packet inspection API.

    Sample indices use the 2 Msps input clock with channel-filter delay removed.
    """
    from .grc.generated import gateway_class

    frequencies = tuple(frequencies)
    spreading_factors = tuple(spreading_factors)
    if (
        isinstance(center_frequency, bool)
        or not isinstance(center_frequency, Real)
        or not np.isfinite(center_frequency)
        or center_frequency <= 0
    ):
        raise ValueError("Gateway center frequency must be finite and positive")
    if not frequencies or len(set(frequencies)) != len(frequencies):
        raise ValueError("Gateway frequencies must be nonempty and unique")
    if not spreading_factors or len(set(spreading_factors)) != len(spreading_factors):
        raise ValueError("Gateway spreading factors must be nonempty and unique")
    profiles = [
        RadioProfile(frequency=frequency, sf=sf) for frequency in frequencies for sf in spreading_factors
    ]
    if any(abs(frequency - center_frequency) + 100_000 >= WIDEBAND_RATE / 2 for frequency in frequencies):
        raise ValueError("Channel is outside the configured wideband input")
    receiver = gateway_class(len(frequencies), spreading_factors)(
        frequencies=frequencies, center_frequency=center_frequency, keep_packets=keep_packets
    )
    receiver.filters = [getattr(receiver, f"ch{channel}_filter") for channel in range(len(frequencies))]
    receiver.receivers = [
        (
            profile,
            getattr(receiver, f"ch{channel}_sf{profile.sf}_rx"),
            getattr(receiver, f"ch{channel}_sf{profile.sf}_collector"),
        )
        for channel in range(len(frequencies))
        for profile in profiles[channel * len(spreading_factors) : (channel + 1) * len(spreading_factors)]
    ]

    def packets():
        return [(packet, profile) for profile, _, sink in receiver.receivers for packet in sink.packets()]

    def frames():
        return [record for _, _, sink in receiver.receivers for record in sink.records]

    receiver.packets = packets
    receiver.frames = frames
    return receiver


def finish_graph(graph, timeout=15):
    """Wait for a finite graph, with a bounded shutdown if it stalls."""
    finished = threading.Event()
    errors = []

    def wait_for_graph():
        try:
            graph.wait()
        except Exception as exc:
            errors.append(exc)
        finally:
            finished.set()

    waiter = threading.Thread(target=wait_for_graph, daemon=True)
    waiter.start()
    if not finished.wait(timeout):
        graph.stop()
        waiter.join(timeout=1)
        raise TimeoutError("GNU Radio flowgraph did not finish")
    if errors:
        raise errors[0]


class GNUradioPHY:
    """Finite-IQ runner using the same public LoRaTx/LoRaRx as a live adapter."""

    def encode(self, payload: bytes, profile: RadioProfile) -> np.ndarray:
        validate_tx_payload(payload, profile)
        graph = gr.top_block("encode LoRa burst")
        tx, sink = LoRaTx(profile), BurstCollector()
        graph.connect(tx, sink)
        graph.start()
        try:
            tx.submit(payload)
            if not sink.done.wait(15):
                raise TimeoutError("GNU Radio transmitter did not finish a burst")
        finally:
            graph.stop()
            finish_graph(graph)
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
        source.set_min_output_buffer(16 * 2**profile.sf)
        rx, sink = LoRaRx(profile), PacketCollector(profile)
        connect_channel_effects(
            graph, source, rx, profile.sample_rate, noise_voltage, frequency_offset_hz, seed
        )
        graph.connect(rx, sink)
        if rx.has_sample_timing:
            graph.msg_connect((rx, "timing"), (sink, "timing"))
        graph.start()
        finish_graph(graph)
        return sink.packets()

    def wideband(self, iq, frequency, *, center_frequency=WIDEBAND_CENTER):
        """Lab RF upconverter: 500 ksps channel IQ -> 2 Msps gateway input."""
        graph = gr.top_block("virtual RF upconverter")
        source = blocks.vector_source_c(iq.tolist(), False)
        interpolate = filter.rational_resampler_ccc(interpolation=4, decimation=1)
        shift = blocks.rotator_cc(2 * np.pi * (frequency - center_frequency) / WIDEBAND_RATE)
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
        with_timing=False,
    ):
        if noise_voltage < 0:
            raise ValueError("Noise voltage cannot be negative")
        graph = gr.top_block("virtual wideband gateway")
        pad = np.zeros(20 * 2**12 * 16, dtype=np.complex64)
        source = blocks.vector_source_c(np.concatenate([pad, iq, pad]).tolist(), False)
        receiver = GatewayReceiver(
            frequencies, spreading_factors, keep_packets=True, center_frequency=center_frequency
        )
        connect_channel_effects(
            graph, source, receiver, WIDEBAND_RATE, noise_voltage, frequency_offset_hz, seed
        )
        graph.start()
        finish_graph(graph, 30)
        if with_timing:
            frames = receiver.frames()
            if len(frames) != len(receiver.packets()) or any(f.end_sample is None for f in frames):
                raise RuntimeError("Sample timing is unavailable; build the patched PHY with make phy")
            return [
                replace(f, start_sample=f.start_sample - len(pad), end_sample=f.end_sample - len(pad))
                for f in frames
            ]
        return receiver.packets()

    def decode_capture(
        self, capture, *, frequencies=EU433_CHANNELS, spreading_factors=range(7, 13), with_timing=False
    ):
        """Normalize an SDR/file capture and use the unmodified receiver bank."""
        ratio = capture.sample_rate / WIDEBAND_RATE
        if ratio < 1 or ratio > 32 or abs(ratio - round(ratio)) > 1e-9:
            raise ValueError("Capture rate must be an integer multiple of 2 Msps, up to 64 Msps")
        iq = capture.samples
        normalizer_delay = 0
        if round(ratio) != 1:
            graph = gr.top_block("normalize captured IQ")
            source = blocks.vector_source_c(iq.tolist(), False)
            resample = filter.rational_resampler_ccc(interpolation=1, decimation=round(ratio))
            # With interpolation=1, GNU Radio's rational resampler evaluates
            # its FIR over a look-ahead input window. Its time origin advances
            # by half the tap span, unlike the causal channelizer FIR above.
            normalizer_delay = -(len(resample.taps()) - 1) / 2
            sink = blocks.vector_sink_c()
            graph.connect(source, resample, sink)
            graph.start()
            finish_graph(graph)
            iq = np.asarray(sink.data(), dtype=np.complex64)
        decoded = self.decode_gateway(
            iq,
            center_frequency=capture.center_frequency,
            frequencies=frequencies,
            spreading_factors=spreading_factors,
            with_timing=with_timing,
        )
        if with_timing:
            return [
                replace(
                    f,
                    start_sample=f.start_sample * ratio - normalizer_delay,
                    end_sample=f.end_sample * ratio - normalizer_delay,
                    sample_rate=capture.sample_rate,
                )
                for f in decoded
            ]
        return decoded
