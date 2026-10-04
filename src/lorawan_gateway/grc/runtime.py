"""GRC-facing blocks: compose the existing PHY, never duplicate its DSP."""

import numpy as np
from gnuradio import blocks, filter, gr

from ..backends.iq import IQCapture
from ..phy import WIDEBAND_CENTER, WIDEBAND_RATE, LoRaRx, PacketCollector
from ..radio import RadioProfile


def radio_profile(frequency=433_175_000, sf=7, mode="uplink"):
    if mode not in ("uplink", "downlink", "beacon"):
        raise ValueError("Mode must be uplink, downlink, or beacon")
    return RadioProfile(frequency=frequency, sf=sf, downlink=mode != "uplink", beacon=mode == "beacon")


class LoRaPacketRx(gr.hier_block2):
    """Shared LoRaRx followed by its existing binary PDU collector."""

    def __init__(self, profile):
        super().__init__("LoRa RX PDU", gr.io_signature(1, 1, gr.sizeof_gr_complex), gr.io_signature(0, 0, 0))
        self.message_port_register_hier_out("out")
        self.rx = LoRaRx(profile)
        self.collector = PacketCollector(profile, keep_packets=False)
        self.connect(self, self.rx, self.collector)
        self.msg_connect((self.collector, "out"), (self, "out"))


class IQRecordingSource(gr.hier_block2):
    """NPZ capture -> normalized 2 Msps stream for the same GatewayReceiver.

    Leading/trailing silence flushes finite recordings and separates repetitions.
    No packet timing or transmit-side tags are passed to the receiver.
    """

    def __init__(self, filename, center_frequency=WIDEBAND_CENTER, repeat=True):
        super().__init__(
            "IQ Recording Source", gr.io_signature(0, 0, 0), gr.io_signature(1, 1, gr.sizeof_gr_complex)
        )
        capture = IQCapture.load(filename)
        self.sample_rate = WIDEBAND_RATE
        self.center_frequency = capture.center_frequency
        if abs(capture.center_frequency - center_frequency) > 1:
            raise ValueError(
                f"Recording center is {capture.center_frequency} Hz; set the graph center to match"
            )
        ratio = capture.sample_rate / WIDEBAND_RATE
        if ratio < 1 or ratio > 32 or abs(ratio - round(ratio)) > 1e-9:
            raise ValueError("Capture rate must be an integer multiple of 2 Msps, up to 64 Msps")
        # 20 symbols at SF12, measured at the recording's native sample rate.
        padding = np.zeros(round(20 * 2**12 * capture.sample_rate / 125_000), dtype=np.complex64)
        self.source = blocks.vector_source_c(
            np.concatenate([padding, capture.samples, padding]).tolist(), repeat
        )
        self.normalizer = (
            filter.rational_resampler_ccc(interpolation=1, decimation=round(ratio))
            if ratio != 1
            else blocks.multiply_const_cc(1.0)
        )
        self.connect(self.source, self.normalizer, self)
