"""Linear shared RF medium on one absolute sample clock.

Signals and additive white Gaussian noise are combined before receiver channel
filters. Re-reading an overlapping time interval returns the same noise samples,
so differences between receivers come from their tuning rather than a new draw.
The model does not include propagation paths, AGC or ADC saturation.
"""

import math
from dataclasses import dataclass
from typing import NamedTuple

import numpy as np
from gnuradio import blocks, filter, gr
from gnuradio.filter import firdes

from ..config import LabConfig
from ..phy import WIDEBAND_CENTER, WIDEBAND_RATE, finish_graph
from ..radio import Transmission


@dataclass(frozen=True)
class AirBurst:
    """A scheduled transmission and its wideband samples, including filter tail."""

    tx: Transmission
    iq: np.ndarray


class BurstGroup(NamedTuple):
    """Connected interval of overlapping transmissions to demodulate together."""

    start: float
    end: float
    bursts: tuple[AirBurst, ...]


class RadioMedium:
    # Five seconds at 2 Msps uses 80 MB for the complex64 RF array alone.
    max_span = 5.0
    filter_tail = 0.002
    noise_block_samples = 65_536

    def __init__(
        self, phy, *, center_frequency=WIDEBAND_CENTER, noise_voltage=0.0, frequency_offset_hz=0.0, seed=1
    ):
        self.phy = phy
        if (
            isinstance(center_frequency, bool)
            or not isinstance(center_frequency, int)
            or center_frequency <= 0
        ):
            raise ValueError("RF center frequency must be a positive integer")
        self.center_frequency = center_frequency
        self.channel = LabConfig(noise_voltage, frequency_offset_hz, seed)
        self.bursts: list[AirBurst] = []

    def validate_transmission(self, tx, *, amplitude=1.0, frequency_offset_hz=0.0):
        """Validate a signal before allocating samples or changing the medium."""
        if not math.isfinite(amplitude) or amplitude < 0 or not math.isfinite(frequency_offset_hz):
            raise ValueError("Invalid transmitter impairment")
        offset = tx.profile.frequency - self.center_frequency + frequency_offset_hz
        offset += self.channel.frequency_offset_hz
        if abs(offset) + 100_000 >= WIDEBAND_RATE / 2:
            raise ValueError("Transmission is outside the simulated RF band")
        self._sample_interval(tx.start_time, tx.end_time + self.filter_tail)

    def prepare(self, tx, *, amplitude=1.0, frequency_offset_hz=0.0):
        """Generate a burst without publishing it to other receivers."""
        self.validate_transmission(tx, amplitude=amplitude, frequency_offset_hz=frequency_offset_hz)
        iq = self.phy.wideband(
            self.phy.encode(tx.payload, tx.profile),
            tx.profile.frequency,
            center_frequency=self.center_frequency,
        )
        length = round((tx.end_time - tx.start_time + self.filter_tail) * WIDEBAND_RATE)
        iq = iq[:length].copy()
        if frequency_offset_hz:
            iq *= np.exp(2j * np.pi * frequency_offset_hz * np.arange(len(iq)) / WIDEBAND_RATE)
        iq *= amplitude
        return AirBurst(tx, iq)

    def add(self, tx, *, amplitude=1.0, frequency_offset_hz=0.0):
        """Publish one valid waveform; failure leaves the medium unchanged."""
        burst = self.prepare(tx, amplitude=amplitude, frequency_offset_hz=frequency_offset_hz)
        self.bursts.append(burst)
        return burst

    def _sample_interval(self, start, end):
        if not math.isfinite(start) or not math.isfinite(end) or start < 0:
            raise ValueError("RF times must be finite and nonnegative")
        if not 0 < end - start <= self.max_span:
            raise ValueError("RF interval must be positive and at most 5 seconds")
        first, last = round(start * WIDEBAND_RATE), round(end * WIDEBAND_RATE)
        if first == last:
            raise ValueError("RF interval must contain at least one sample")
        return first, last

    def _add_noise(self, samples, first):
        """Use absolute block indices as random streams, independent of slicing.

        noise_voltage is complex RMS voltage: E[|noise|^2] = noise_voltage^2.
        Both components have variance noise_voltage^2 / 2. This is a numerical
        RF amplitude, not a calibrated SNR or receiver sensitivity.
        """
        if self.channel.noise_voltage == 0:
            return
        size = self.noise_block_samples
        last = first + len(samples)
        scale = self.channel.noise_voltage / math.sqrt(2)
        for index in range(first // size, (last - 1) // size + 1):
            rng = np.random.default_rng(np.random.SeedSequence([self.channel.seed, index]))
            noise = rng.standard_normal((size, 2), dtype=np.float32)
            lo, hi = max(first, index * size), min(last, (index + 1) * size)
            part = noise[lo - index * size : hi - index * size]
            samples[lo - first : hi - first] += scale * (part[:, 0] + 1j * part[:, 1])

    def render(self, start, end):
        """Return one common RF interval before any receiver-specific filtering."""
        first, last = self._sample_interval(start, end)
        result = np.zeros(last - first, dtype=np.complex64)
        for burst in self.bursts:
            offset = round(burst.tx.start_time * WIDEBAND_RATE) - first
            lo, hi = max(0, offset), min(len(result), offset + len(burst.iq))
            if lo < hi:
                result[lo:hi] += burst.iq[lo - offset : hi - offset]
        frequency_offset = self.channel.frequency_offset_hz
        if frequency_offset:
            # The common frequency offset is applied once, before channelization.
            sample_times = (first + np.arange(len(result))) / WIDEBAND_RATE
            result *= np.exp(2j * np.pi * frequency_offset * sample_times)
        self._add_noise(result, first)
        return result

    def groups(self, bursts):
        """Partition bursts by overlap, preserving their start-time order."""
        groups: list[BurstGroup] = []
        for burst in sorted(bursts, key=lambda item: item.tx.start_time):
            end = burst.tx.end_time + self.filter_tail
            if groups and burst.tx.start_time <= groups[-1].end:
                previous = groups[-1]
                groups[-1] = BurstGroup(previous.start, max(previous.end, end), (*previous.bursts, burst))
            else:
                groups.append(BurstGroup(burst.tx.start_time, end, (burst,)))
        for group in groups:
            self._sample_interval(group.start, group.end)
        return groups

    def device_iq(self, start, end, profile):
        """Tune one receiver into the shared band, including noise and interferers."""
        iq = self.render(start, end + self.filter_tail)
        graph = gr.top_block("end device RF tuning")
        source = blocks.vector_source_c(iq.tolist(), False)
        channel = filter.freq_xlating_fir_filter_ccc(
            4,
            firdes.low_pass(1.0, WIDEBAND_RATE, 70_000, 25_000),
            profile.frequency - self.center_frequency,
            WIDEBAND_RATE,
        )
        sink = blocks.vector_sink_c()
        graph.connect(source, channel, sink)
        graph.start()
        finish_graph(graph)
        return np.asarray(sink.data(), dtype=np.complex64)

    def discard_before(self, at):
        """Release completed waveforms when no pending reception needs them."""
        self.bursts = [burst for burst in self.bursts if burst.tx.end_time + self.filter_tail > at]
