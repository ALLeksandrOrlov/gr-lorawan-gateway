"""Adapt a continuous GNU Radio receiver and a SoapySDR stream to the service."""

import queue
import time
from dataclasses import dataclass

from ..backends.base import BackendError
from ..forwarder import Uplink
from ..hardware.receiver import ReceiverEpoch
from ..hardware.transport import HackRFRadio, PreparedIQ, resample_tx
from ..phy import WIDEBAND_RATE
from ..radio import RU864_CHANNELS, RadioProfile


@dataclass(frozen=True)
class Burst:
    waveform: object

    @property
    def nbytes(self):
        return self.waveform.samples.nbytes


class SDREncoder:
    """Encode a PHY frame independently of a device's live receive state."""

    def __init__(self, sample_rate):
        self.sample_rate = sample_rate

    def prepare(self, payload, profile):
        waveform = resample_tx(payload, profile, self.sample_rate)
        return Burst(PreparedIQ(waveform, self.sample_rate))


class SDRPort:
    """One physical SDR with honest host-clock timing and bounded packet buffers."""

    def __init__(self, config, emit, stopped):
        if not config.allow_host_timing:
            raise ValueError("This SDR port requires allow_host_timing=true in its configuration")
        self.config = config
        self.emit = emit
        self.stopped = stopped
        self.messages = queue.Queue(maxsize=256)
        self.epoch = None
        self.next_diagnostic = 0
        self.radio = HackRFRadio(
            config.device_args,
            sample_rate=config.sample_rate,
            center_frequency=config.center_frequency,
            rx_gains=config.rx_gains,
            tx_gain=config.tx_gain,
        )

    def now(self):
        return time.monotonic()

    def __enter__(self):
        try:
            self._start_receive()
        except BaseException:
            self.radio.close()
            raise
        return self

    def __exit__(self, *_):
        try:
            self._stop_receive()
        finally:
            self.radio.close()

    def _start_receive(self):
        self.epoch = ReceiverEpoch(
            self.radio,
            self.config.spreading_factors,
            self.messages,
            iq_directory=self.config.iq_directory,
        )
        self.epoch.start()
        self.emit(
            "rx_started",
            epoch=self.radio.epoch,
            timing="sample_index_with_host_anchor",
            sample_rate=self.radio.sample_rate,
            hardware=self.radio.hardware_info,
        )

    def _stop_receive(self):
        epoch, self.epoch = self.epoch, None
        if epoch is not None:
            epoch.stop()
        discarded = 0
        while not self.messages.empty():
            self.messages.get_nowait()
            discarded += 1
        self.emit(
            "rx_stopped",
            discarded_incomplete_epoch_packets=discarded,
            observation=self.radio.rx_observation(),
        )

    def receive(self):
        if self.epoch is None:
            return []
        if self.config.iq_directory is not None and self.now() >= self.next_diagnostic:
            self.next_diagnostic = self.now() + 1
            self.emit(
                "rx_diagnostics",
                epoch=self.radio.epoch,
                observation=self.radio.rx_observation(),
                branches=[
                    dict(frequency=profile.frequency, sf=profile.sf, **sink.diagnostics)
                    for profile, _, sink in self.epoch.receiver.receivers
                ],
            )
        for error in (self.epoch.source.error, self.epoch.messages.error):
            if error is not None:
                raise BackendError(str(error)) from error
        result = []
        for _ in range(64):
            try:
                payload, metadata, observed = self.messages.get_nowait()
            except queue.Empty:
                break
            end = self.epoch.end_time(metadata)
            profile = RadioProfile(frequency=int(metadata["frequency"]), sf=int(metadata["sf"]))
            result.append(
                Uplink(
                    payload,
                    profile,
                    end,
                    rssi=metadata.get("rssi"),
                    snr=metadata.get("snr"),
                    channel=RU864_CHANNELS.index(profile.frequency),
                )
            )
            self.emit(
                "rx_timing",
                epoch=self.radio.epoch,
                end_time=end,
                observed=observed,
                decode_delay=observed - end,
                sample_boundary=metadata.get("rx_end_sample"),
                # Reconstruct the exact anchor used for this packet. The RX
                # thread can update its live estimate before the next read.
                anchor_used=end - metadata["rx_end_sample"] / WIDEBAND_RATE - self.epoch.normalizer_shift,
                normalizer_shift=self.epoch.normalizer_shift,
                observation=self.radio.rx_observation(),
            )
        return result

    def prepare(self, payload, profile):
        return SDREncoder(self.radio.sample_rate).prepare(payload, profile)

    def transmit(self, burst, transmission):
        began = self.now()
        self._stop_receive()
        try:
            return self.radio.transmit_iq(
                burst.waveform,
                transmission.profile.frequency,
                start_at=transmission.start_time - self.config.tx_advance,
                stop_event=self.stopped,
            )
        finally:
            if not self.stopped.is_set():
                self._start_receive()
            self.emit(
                "radio_turnaround",
                pause_seconds=self.now() - began,
                observation="host_receive_pause_not_measured_RF_blind_time",
            )
