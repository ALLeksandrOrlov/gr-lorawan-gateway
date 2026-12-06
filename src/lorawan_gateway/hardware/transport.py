"""Finite and continuous half-duplex streams over the public SoapySDR API.

All times here are host monotonic observations, not hardware RF timestamps.
The caller owns RX/TX transitions: a new reception always starts a new epoch.
"""

import math
import time
from dataclasses import dataclass, field
from numbers import Integral

import numpy as np

from ..backends.base import BackendError
from ..backends.soapy import native_kwargs, soapy_module


@dataclass(frozen=True, init=False, eq=False)
class PreparedIQ:
    """Validated, normalized samples with trailing silence, owned independently.

    The array is backed by immutable bytes, so its write flag cannot be enabled
    and the caller's original array cannot change a queued transmission. No
    driver operation is needed to prepare it while the radio is receiving.
    """

    samples: np.ndarray = field(repr=False)
    sample_rate: int
    source_samples: int
    prepare_started_host_time: float
    prepared_host_time: float
    prepare_seconds: float

    def __init__(self, iq, sample_rate):
        began = time.monotonic()
        if isinstance(sample_rate, bool) or not isinstance(sample_rate, Integral) or sample_rate <= 0:
            raise ValueError("TX sample rate must be a positive integer")
        iq = np.asarray(iq)
        if iq.ndim != 1 or iq.dtype != np.complex64 or not len(iq) or not np.isfinite(iq).all():
            raise ValueError("TX expects finite one-dimensional complex64 IQ")
        if len(iq) / sample_rate > 5:
            raise ValueError("One bench transmission may not exceed five seconds")
        peak = max(1.0, float(np.max(np.abs(iq))))
        if not math.isfinite(peak):
            raise ValueError("TX sample magnitude exceeds the complex64 range")
        waveform = np.zeros(len(iq) + math.ceil(0.1 * sample_rate), dtype=np.complex64)
        # out= avoids a second full-size complex temporary for long SF12 bursts.
        np.multiply(iq, 0.2 / peak, out=waveform[: len(iq)])
        immutable = np.frombuffer(waveform.tobytes(), dtype=np.complex64)
        prepared = time.monotonic()
        for name, value in {
            "samples": immutable,
            "sample_rate": int(sample_rate),
            "source_samples": len(iq),
            "prepare_started_host_time": began,
            "prepared_host_time": prepared,
            "prepare_seconds": prepared - began,
        }.items():
            object.__setattr__(self, name, value)


def resample_tx(payload, profile, sample_rate=8_000_000):
    """Encode through the common PHY and interpolate a finite, padded burst."""
    from gnuradio import filter, gr

    from ..phy import GNUradioPHY, finish_graph

    ratio = sample_rate / profile.sample_rate
    if ratio != round(ratio) or not 1 <= ratio <= 40:
        raise ValueError("TX rate must be an integer multiple of 500 ksps")
    waveform = GNUradioPHY().encode(payload, profile)
    # Preserve the actual packet and enough tail for the interpolation filter.
    length = round((profile.airtime(len(payload)) + 0.005) * profile.sample_rate)
    waveform = waveform[:length]
    if ratio == 1:
        return waveform

    class ArraySource(gr.sync_block):
        """Feed bounded NumPy slices without boxing a whole burst as Python objects."""

        def __init__(self):
            super().__init__("TX array source", in_sig=None, out_sig=[np.complex64])
            self.offset = 0

        def work(self, inputs, outputs):
            count = min(len(outputs[0]), len(waveform) - self.offset)
            if count == 0:
                return -1
            outputs[0][:count] = waveform[self.offset : self.offset + count]
            self.offset += count
            return count

    class ArraySink(gr.sync_block):
        """Collect bounded chunks while the independent live RX thread keeps running."""

        def __init__(self):
            super().__init__("TX array sink", in_sig=[np.complex64], out_sig=None)
            self.parts = []

        def work(self, inputs, outputs):
            self.parts.append(inputs[0].copy())
            return len(inputs[0])

    graph = gr.top_block("hardware TX rate conversion")
    source = ArraySource()
    resample = filter.rational_resampler_ccc(interpolation=round(ratio), decimation=1)
    sink = ArraySink()
    graph.connect(source, resample, sink)
    graph.start()
    finish_graph(graph)
    # A long SF12 burst contains millions of samples. vector_sink.data() would
    # create one Python object per sample while holding the GIL, starving the
    # concurrent USB RX reader. NumPy copies avoid that unbounded pause.
    return np.concatenate(sink.parts)


class HackRFRadio:
    """HackRF transport with explicit low-gain settings and bounded I/O.

    HackRF uses separate named LNA/VGA/AMP gains. SoapySDR supplies the HackRF
    driver and streaming API used by this transport.
    This transport does not claim support for hardware-scheduled transmissions.
    """

    def __init__(
        self,
        device_args,
        sample_rate=8_000_000,
        center_frequency=869_000_000,
        rx_gains=None,
        tx_gain=0,
        receive_only=False,
    ):
        if not isinstance(device_args, dict) or device_args.get("driver") != "hackrf":
            raise ValueError("The gateway supports HackRF only")
        if sample_rate not in (2_000_000, 4_000_000, 8_000_000, 16_000_000):
            raise ValueError("Hardware rate must be 2, 4, 8 or 16 Msps")
        if not isinstance(receive_only, bool):
            raise ValueError("receive_only must be a boolean")
        self.receive_only = receive_only
        self.api = soapy_module()
        self.device = self.api.Device(native_kwargs(self.api, device_args))
        self.sample_rate = sample_rate
        self.center_frequency = center_frequency
        self.rx_stream = None
        self.tx_stream = None
        self.receiving = False
        self.closed = False
        self.samples_read = 0
        self.anchor = None
        self.epoch = 0
        self.last_read = None
        self.first_read = None
        self.read_calls = 0
        self.max_read_gap = 0.0
        self.max_read_seconds = 0.0
        self.last_driver_result = None
        self.last_rx_start = None
        self.last_rx_stop = None
        self.last_rx_fault = None
        self.last_tx_observation = None
        self._rx_time_anchor = None
        self._rx_failed = False
        self.hardware_info = dict(self.device.getHardwareInfo())
        rx, tx = self.api.SOAPY_SDR_RX, self.api.SOAPY_SDR_TX
        try:
            for direction in (rx,) if receive_only else (rx, tx):
                self.device.setSampleRate(direction, 0, sample_rate)
                self.device.setFrequency(direction, 0, center_frequency)
                if abs(self.device.getSampleRate(direction, 0) - sample_rate) > 1:
                    raise BackendError("Driver did not apply the requested sample rate")
            gains = {"LNA": 16, "VGA": 16, "AMP": 0} if rx_gains is None else rx_gains
            for name, value in gains.items():
                if name not in self.device.listGains(rx, 0):
                    raise BackendError(f"Unsupported RX gain {name}")
                self.device.setGain(rx, 0, name, value)
            if not receive_only:
                if "AMP" in self.device.listGains(tx, 0):
                    self.device.setGain(tx, 0, "AMP", 0)
                if "VGA" in self.device.listGains(tx, 0):
                    self.device.setGain(tx, 0, "VGA", tx_gain)
                else:
                    self.device.setGain(tx, 0, tx_gain)
            self.device.writeSetting("bias_tx", "false")
        except Exception:
            self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def start_receive(self):
        """Begin an independent sample-clock epoch; no prior samples are joined."""
        if self.receiving:
            raise BackendError("RX is already active")
        began = time.monotonic()
        observation = {"host_entered": began, "timing": "host_driver_calls"}
        self.last_rx_start = observation
        try:
            self.device.setFrequency(self.api.SOAPY_SDR_RX, 0, self.center_frequency)
            tuned = time.monotonic()
            observation["set_frequency_seconds"] = tuned - began
            self.rx_stream = self.device.setupStream(self.api.SOAPY_SDR_RX, self.api.SOAPY_SDR_CF32, [0])
            setup = time.monotonic()
            observation["setup_stream_seconds"] = setup - tuned
            result = self.device.activateStream(self.rx_stream)
            activated = time.monotonic()
            observation.update(
                host_activated=activated, activate_seconds=activated - setup, activation_result=result
            )
            if result != 0:
                self.device.closeStream(self.rx_stream)
                self.rx_stream = None
                raise BackendError(f"Cannot start RX: {result}")
        except Exception as exc:
            observation.update(error=str(exc), error_type=type(exc).__name__)
            self._record_rx_fault(str(exc), operation="start_receive")
            raise
        self.receiving = True
        self.samples_read = 0
        self.anchor = None
        self.last_read = None
        self.first_read = None
        self.read_calls = 0
        self.max_read_gap = 0.0
        self.max_read_seconds = 0.0
        self.last_driver_result = None
        self._rx_time_anchor = None
        self._rx_failed = False
        self.epoch += 1

    def rx_observation(self):
        """Copy a bounded host-side snapshot; never copy samples or query USB.

        The reader updates scalar fields between calls. A concurrent snapshot
        is diagnostic rather than an atomic hardware-clock measurement.
        """
        return {
            "epoch": self.epoch,
            "samples_read": self.samples_read,
            "sample_rate": self.sample_rate,
            "receiving": self.receiving,
            "failed": self._rx_failed,
            "host_anchor": self.anchor,
            "host_first_read": self.first_read,
            "host_last_read": self.last_read,
            "read_calls": self.read_calls,
            "max_host_read_gap_seconds": self.max_read_gap,
            "max_driver_read_seconds": self.max_read_seconds,
            "last_driver_result": None if self.last_driver_result is None else dict(self.last_driver_result),
            "start": None if self.last_rx_start is None else dict(self.last_rx_start),
            "stop": None if self.last_rx_stop is None else dict(self.last_rx_stop),
            "last_fault": None if self.last_rx_fault is None else dict(self.last_rx_fault),
            "timing": "host_observations_with_uncalibrated_sample_anchor",
        }

    def _record_rx_fault(self, reason, *, operation="read_into"):
        self.last_rx_fault = {
            "reason": reason,
            "operation": operation,
            "host_time": time.monotonic(),
            "epoch": self.epoch,
            "samples_read": self.samples_read,
            "driver_result": None if self.last_driver_result is None else dict(self.last_driver_result),
        }

    def _stream_mtu(self, stream):
        """Validate the driver's buffer length before passing it to native I/O."""
        mtu = self.device.getStreamMTU(stream)
        if isinstance(mtu, bool) or not isinstance(mtu, Integral) or mtu <= 0:
            raise BackendError("Driver returned an invalid stream MTU")
        return int(mtu)

    def _invalidate_rx(self, reason):
        self._rx_failed = True
        self._record_rx_fault(reason)
        raise BackendError(reason)

    def read_into(self, output):
        """Read contiguous samples; any reported discontinuity invalidates RX.

        The minimum host arrival minus elapsed sample time reduces application
        scheduling jitter. USB transport delay remains unknown and is logged as
        an uncertainty; this estimate is never advertised as hardware time.
        """
        if not self.receiving:
            raise BackendError("RX is not active")
        if self._rx_failed:
            raise BackendError("Restart RX after a failed sample-clock epoch")
        if (
            not isinstance(output, np.ndarray)
            or output.ndim != 1
            or output.dtype != np.complex64
            or not len(output)
            or not output.flags.c_contiguous
            or not output.flags.aligned
            or not output.flags.writeable
        ):
            raise ValueError("RX expects a writable aligned contiguous one-dimensional complex64 buffer")
        count = min(len(output), self._stream_mtu(self.rx_stream))
        read_started = time.monotonic()
        self.read_calls += 1
        try:
            result = self.device.readStream(self.rx_stream, [output], count, timeoutUs=100_000)
        except Exception as exc:
            self._rx_failed = True
            self._record_rx_fault(f"{type(exc).__name__}: {exc}")
            raise BackendError("RX read failed; restart the sample-clock epoch") from exc
        now = time.monotonic()
        # Fixed-size counters only: no event serialization or IQ copies occur
        # in the GNU Radio reader thread. Errors retain the final driver result.
        self.max_read_seconds = max(self.max_read_seconds, now - read_started)
        self.last_driver_result = {"ret": result.ret, "flags": result.flags}
        if result.flags & getattr(self.api, "SOAPY_SDR_HAS_TIME", 0):
            self.last_driver_result["time_ns"] = result.timeNs
        if result.ret <= 0 or result.ret > count:
            self._invalidate_rx(f"RX failed at sample {self.samples_read}: {result.ret}")
        if result.flags & getattr(self.api, "SOAPY_SDR_END_ABRUPT", 0):
            self._invalidate_rx("RX stream discontinuity")
        if result.flags & getattr(self.api, "SOAPY_SDR_END_BURST", 0):
            self._invalidate_rx("Unexpected end of continuous RX stream")
        if result.flags & getattr(self.api, "SOAPY_SDR_HAS_TIME", 0):
            timestamp = result.timeNs
            if isinstance(timestamp, bool) or not isinstance(timestamp, Integral):
                self._invalidate_rx("Invalid RX hardware timestamp")
            if self._rx_time_anchor is not None:
                first_sample, first_time = self._rx_time_anchor
                expected = first_time + round((self.samples_read - first_sample) * 1e9 / self.sample_rate)
                # Integer nanosecond rounding is allowed; even one missing
                # sample at the supported rates is a larger discontinuity.
                if abs(timestamp - expected) > 1:
                    self._invalidate_rx("RX hardware timestamp discontinuity")
            else:
                self._rx_time_anchor = (self.samples_read, int(timestamp))
        self.samples_read += result.ret
        estimate = now - self.samples_read / self.sample_rate
        self.anchor = estimate if self.anchor is None else min(self.anchor, estimate)
        if self.first_read is None:
            self.first_read = now
        if self.last_read is not None:
            self.max_read_gap = max(self.max_read_gap, now - self.last_read)
        self.last_read = now
        return result.ret

    def stop_receive(self):
        """Stop after the reader thread has exited, then discard driver buffers."""
        if self.rx_stream is not None:
            began = time.monotonic()
            observation = {
                "host_entered": began,
                "epoch": self.epoch,
                "samples_read": self.samples_read,
                "timing": "host_driver_calls",
            }
            self.last_rx_stop = observation
            try:
                if self.receiving:
                    self.device.deactivateStream(self.rx_stream)
            finally:
                self.receiving = False
                deactivated = time.monotonic()
                observation["deactivate_seconds"] = deactivated - began
                try:
                    self.device.closeStream(self.rx_stream)
                    self.rx_stream = None
                finally:
                    finished = time.monotonic()
                    observation.update(
                        host_finished=finished,
                        close_seconds=finished - deactivated,
                        elapsed_seconds=finished - began,
                    )

    def prepare_iq(self, iq):
        """Perform all full-array work without changing the receiver or driver."""
        return PreparedIQ(iq, self.sample_rate)

    def _observe_tx_status(self, stream, observation, phase):
        """Poll optional asynchronous driver status without waiting or logging IQ.

        Successful writes only establish that the driver accepted samples. A
        driver can report starvation separately through readStreamStatus. Keep
        fixed-size phase summaries: startup and silence after the burst can
        legitimately starve, so neither is evidence of a damaged payload.
        """
        status = observation["stream_status"]
        if status["available"] is False:
            return
        reader = getattr(self.device, "readStreamStatus", None)
        if reader is None:
            status.update(available=False, reason="driver_method_unavailable")
            return
        try:
            result = reader(stream, timeoutUs=0)
            code = int(result.ret)
        except Exception as exc:
            # This is an optional diagnostic API, not a second TX operation.
            # A driver without it must retain its ordinary transmit semantics.
            status.update(available=False, reason=f"{type(exc).__name__}: {exc}")
            return
        status["polls"] += 1
        if code == getattr(self.api, "SOAPY_SDR_NOT_SUPPORTED", -5):
            status.update(available=False, reason="driver_not_supported")
            return
        status["available"] = True
        snapshot = {
            "host_time": time.monotonic(),
            "samples_written": observation["samples_written"],
            "code": code,
        }
        summary = status["phases"].setdefault(
            phase, {"polls": 0, "underflows": 0, "other_events": 0, "first": snapshot}
        )
        summary["polls"] += 1
        summary["last"] = snapshot
        if code == getattr(self.api, "SOAPY_SDR_UNDERFLOW", -7):
            summary["underflows"] += 1
            summary.setdefault("first_underflow", snapshot)
        elif code != getattr(self.api, "SOAPY_SDR_TIMEOUT", -1):
            summary["other_events"] += 1
            summary["last_other_event"] = snapshot

    def transmit_iq(self, iq, frequency, *, start_at=None, stop_event=None):
        """Transmit one finite IQ burst at low digital amplitude, then stop TX.

        Full driver buffers and trailing silence avoid leaving a partial USB
        buffer unpublished. Scheduled callers supply PreparedIQ; raw-PHY callers
        may supply an array for immediate preparation. Only the final partial
        MTU needs padding after stream setup, never the entire prepared array.
        Wait for start_at, an optional host activation target, then recheck the
        deadline after waking: a late or cancelled burst must not activate TX.
        Completion remains a host observation, not a measured RF end.
        RX must already be stopped.
        """
        if self.receive_only:
            raise BackendError("Transmission is disabled for a receive-only radio")
        if self.receiving:
            raise BackendError("Stop the RX reader before transmitting")
        if frequency not in (868_900_000, 869_100_000):
            raise ValueError("This bench TX uses only the two default RU864 channels")
        if start_at is not None and not math.isfinite(start_at):
            raise ValueError("TX activation target must be finite")
        called = time.monotonic()
        prepared_in_advance = isinstance(iq, PreparedIQ)
        prepared_iq = iq if prepared_in_advance else self.prepare_iq(iq)
        if prepared_iq.sample_rate != self.sample_rate:
            raise ValueError("Prepared IQ sample rate differs from the radio")
        samples = prepared_iq.samples
        setup_started = time.monotonic()
        observation = {
            "host_call_started": called,
            "frequency": frequency,
            "timing": "host_best_effort",
            "write_calls": 0,
            "samples_written": 0,
            "max_write_seconds": 0.0,
            "max_inter_write_gap_seconds": 0.0,
            "stream_status": {
                "available": None,
                "polls": 0,
                "phases": {},
                "meaning": "driver_notifications_not_measured_RF_timestamps",
            },
            "prepared_in_advance": prepared_in_advance,
            "host_prepare_started": prepared_iq.prepare_started_host_time,
            "host_prepared": prepared_iq.prepared_host_time,
            "prepare_seconds": prepared_iq.prepare_seconds,
            "prepare_advance_seconds": (
                called - prepared_iq.prepared_host_time if prepared_in_advance else 0.0
            ),
        }
        self.last_tx_observation = observation
        try:
            self.device.setFrequency(self.api.SOAPY_SDR_TX, 0, frequency)
            tuned = time.monotonic()
            observation["set_frequency_seconds"] = tuned - setup_started
            stream = self.device.setupStream(self.api.SOAPY_SDR_TX, self.api.SOAPY_SDR_CF32, [0])
        except Exception as exc:
            observation.update(error=str(exc), error_type=type(exc).__name__, host_failed=time.monotonic())
            raise
        self.tx_stream = stream
        started = time.monotonic()
        observation.update(host_started=started, setup_stream_seconds=started - tuned)
        active = False
        try:
            mtu = self._stream_mtu(stream)
            full_samples = len(samples) // mtu * mtu
            remainder = len(samples) - full_samples
            tail = None
            if remainder:
                tail = np.zeros(mtu, dtype=np.complex64)
                tail[:remainder] = samples[full_samples:]
            total = full_samples + (mtu if remainder else 0)
            ready = time.monotonic()
            observation.update(
                samples=total,
                host_stream_prepared=ready,
                mtu_padding_seconds=ready - started,
                pre_activation_setup_seconds=ready - setup_started,
            )
            if start_at is not None:
                remaining = start_at - ready
                observation.update(
                    target_host_time=start_at,
                    requested_wait_seconds=remaining,
                    before_wait_host_time=ready,
                )
                if remaining > 0:
                    if stop_event is None:
                        time.sleep(remaining)
                    else:
                        stop_event.wait(remaining)
            if stop_event is not None and stop_event.is_set():
                observation["status"] = "cancelled"
                return observation
            activating = time.monotonic()
            if start_at is not None:
                lateness = activating - start_at
                observation["host_start_delta_seconds"] = lateness
                if lateness > 0.020:
                    observation.update(status="missed", lateness=lateness)
                    return observation
            observation["host_activate_started"] = activating
            result = self.device.activateStream(stream)
            observation["activation_result"] = result
            if result != 0:
                raise BackendError(f"Cannot start TX: {result}")
            active = True
            activated = time.monotonic()
            observation.update(host_activated=activated, activate_seconds=activated - activating)
            # SoapyHackRF begins with empty callback buffers. Clear and record
            # their expected startup notification before observing later writes.
            self._observe_tx_status(stream, observation, "startup")
            # A stalled writer can miss a LoRaWAN window even when a driver
            # eventually accepts all samples. Report that experiment as failed.
            deadline = activated + total / self.sample_rate + 0.5
            offset = 0
            previous_write_finished = None
            while offset < total:
                write_started = time.monotonic()
                if previous_write_finished is None:
                    observation["host_first_write_started"] = write_started
                else:
                    observation["max_inter_write_gap_seconds"] = max(
                        observation["max_inter_write_gap_seconds"], write_started - previous_write_finished
                    )
                remaining = deadline - write_started
                if remaining <= 0:
                    raise BackendError("TX write deadline exceeded")
                # Partial driver writes may resume inside either the immutable
                # prefix or the one padded final buffer; never duplicate samples.
                if offset < full_samples:
                    count = min(mtu, full_samples - offset)
                    chunk = samples[offset : offset + count]
                else:
                    count = total - offset
                    chunk = tail[offset - full_samples : offset - full_samples + count]
                result = self.device.writeStream(
                    stream,
                    [chunk],
                    count,
                    timeoutUs=max(1, min(100_000, math.ceil(remaining * 1e6))),
                )
                written = time.monotonic()
                if previous_write_finished is None:
                    observation["host_first_write_finished"] = written
                previous_write_finished = written
                observation["write_calls"] += 1
                observation["last_write_result"] = result.ret
                observation["max_write_seconds"] = max(
                    observation["max_write_seconds"], written - write_started
                )
                if result.ret <= 0 or result.ret > count:
                    raise BackendError(f"TX failed at sample {offset}: {result.ret}")
                observation["samples_written"] = offset + result.ret
                if written > deadline:
                    raise BackendError("TX write deadline exceeded")
                offset += result.ret
                self._observe_tx_status(stream, observation, "writing")
            writes_finished = previous_write_finished
            # The default SoapyHackRF queue holds 15 MTUs; libhackrf adds
            # four USB transfers, followed by the device's 32 KiB CS8 FIFO.
            # Retain a scheduling margin, without claiming a measured RF end.
            drain = (19 * mtu + 32_768 / 2) / self.sample_rate + 0.050
            observation.update(
                host_writes_finished=writes_finished,
                write_seconds=writes_finished - activated,
                drain_seconds=drain,
            )
            self._observe_tx_status(stream, observation, "before_drain")
            time.sleep(drain)
            self._observe_tx_status(stream, observation, "end_silence")
            observation["status"] = "completed"
        except BaseException as exc:
            observation.update(error=str(exc), error_type=type(exc).__name__, host_failed=time.monotonic())
            raise
        finally:
            stopping = time.monotonic()
            try:
                if active:
                    self.device.deactivateStream(stream)
            finally:
                deactivated = time.monotonic()
                observation["deactivate_seconds"] = deactivated - stopping
                try:
                    self.device.closeStream(stream)
                    self.tx_stream = None
                finally:
                    finished = time.monotonic()
                    observation.update(host_finished=finished, close_seconds=finished - deactivated)
        return dict(observation)

    def close(self):
        if self.closed:
            return
        self.stop_receive()
        if self.tx_stream is not None:
            self.device.deactivateStream(self.tx_stream)
            self.device.closeStream(self.tx_stream)
            self.tx_stream = None
        self.closed = True
        self.device = None
