"""Continuous GNU Radio reception with one sample origin per SDR RX epoch."""

import queue
import threading
import time

import numpy as np
import pmt
from gnuradio import filter, gr

from ..backends.base import BackendError
from ..phy import WIDEBAND_RATE, GatewayReceiver, finish_graph
from ..radio import RU864


class IQSource(gr.sync_block):
    """Read one contiguous SDR epoch; a lost buffer stops this graph."""

    def __init__(self, radio):
        super().__init__("physical SDR input", in_sig=None, out_sig=[np.complex64])
        self.radio = radio
        self.finished = threading.Event()
        self.error = None
        self.recorder = None

    def work(self, inputs, outputs):
        if self.finished.is_set():
            return -1
        try:
            count = self.radio.read_into(outputs[0])
            if self.recorder is not None:
                self.recorder.append(outputs[0][:count])
            return count
        except Exception as exc:
            if not self.finished.is_set():
                self.error = exc
            return -1


class PacketMessages(gr.basic_block):
    """Move accepted PHY PDUs to the main thread without running MAC in DSP."""

    def __init__(self, messages):
        super().__init__("physical gateway packets", in_sig=None, out_sig=None)
        self.messages = messages
        self.error = None
        self.message_port_register_in(pmt.intern("in"))
        self.set_msg_handler(pmt.intern("in"), self.receive)

    def receive(self, message):
        metadata = pmt.to_python(pmt.car(message))
        payload = bytes(pmt.u8vector_elements(pmt.cdr(message)))
        try:
            self.messages.put_nowait((payload, metadata, time.monotonic()))
        except queue.Full:
            self.error = BackendError("Decoded packet queue overflowed")


class ReceiverEpoch:
    """A new graph and sample origin after every half-duplex interruption."""

    def __init__(self, radio, spreading_factors, messages, *, iq_directory=None):
        self.radio = radio
        self.iq_directory = iq_directory
        self.graph = gr.top_block("RU864 physical gateway RX")
        self.source = IQSource(radio)
        self.receiver = GatewayReceiver(
            frequencies=RU864.uplink_channels,
            spreading_factors=spreading_factors,
            center_frequency=radio.center_frequency,
        )
        if not all(rx.has_sample_timing for _, rx, _ in self.receiver.receivers):
            raise BackendError("Build the sample-timing PHY patch with make phy")
        self.messages = PacketMessages(messages)
        ratio = radio.sample_rate // WIDEBAND_RATE
        self.normalizer_shift = 0.0
        if ratio == 1:
            self.graph.connect(self.source, self.receiver)
        else:
            self.normalizer = filter.rational_resampler_ccc(interpolation=1, decimation=ratio)
            # GNU Radio's rational FIR looks ahead: undo its advance in the
            # source sample clock, as in GNUradioPHY.decode_capture.
            self.normalizer_shift = (len(self.normalizer.taps()) - 1) / 2 / radio.sample_rate
            self.graph.connect(self.source, self.normalizer, self.receiver)
        self.graph.msg_connect((self.receiver, "out"), (self.messages, "in"))

    def start(self):
        self.radio.start_receive()
        try:
            if self.iq_directory is not None:
                from .recording import IQRecorder

                self.source.recorder = IQRecorder(self.iq_directory, self.radio)
            self.graph.start()
        except Exception:
            self.radio.stop_receive()
            if self.source.recorder is not None:
                self.source.recorder.close()
            raise

    def end_time(self, metadata):
        if self.radio.anchor is None or "rx_end_sample" not in metadata:
            raise BackendError("No sample-clock estimate for received frame")
        return self.radio.anchor + metadata["rx_end_sample"] / WIDEBAND_RATE + self.normalizer_shift

    def stop(self):
        self.source.finished.set()
        try:
            self.graph.stop()
            finish_graph(self.graph, timeout=3)
        finally:
            self.radio.stop_receive()
            if self.source.recorder is not None:
                self.source.recorder.close()
