"""Host-side stream invariants exercised with a driver that never opens USB."""

from types import SimpleNamespace

import numpy as np
import pytest

from lorawan_gateway.backends.base import BackendError, RadioCapabilities
from lorawan_gateway.gateway import Gateway, ScheduleError
from lorawan_gateway.hardware import transport
from lorawan_gateway.radio import RU864, Transmission


class Clock:
    def __init__(self):
        self.now = 10.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class Driver:
    def __init__(self, clock):
        self.clock = clock
        self.rate = 8_000_000
        self.mtu = 131_072
        self.read_results = []
        self.read_calls = 0
        self.writes = []
        self.write_delays = []
        self.write_limit = None
        self.activate_delay = 0
        self.activated = []
        self.closed = []
        self.deactivated = []
        self.status_results = []
        self.status_calls = []
        self.status_delay = 0

    def getHardwareInfo(self):
        return {"test": "no USB"}

    def setSampleRate(self, direction, channel, rate):
        self.rate = rate

    def getSampleRate(self, direction, channel):
        return self.rate

    def setFrequency(self, *args):
        pass

    def listGains(self, *args):
        return ["LNA", "VGA", "AMP"]

    def setGain(self, *args):
        pass

    def writeSetting(self, *args):
        pass

    def setupStream(self, direction, *args):
        return direction

    def activateStream(self, stream):
        self.clock.now += self.activate_delay
        self.activated.append((stream, self.clock.now))
        return 0

    def deactivateStream(self, stream):
        self.deactivated.append((stream, self.clock.now))
        return 0

    def closeStream(self, stream):
        self.closed.append(stream)

    def getStreamMTU(self, stream):
        return self.mtu

    def readStream(self, stream, buffers, count, **kwargs):
        self.read_calls += 1
        return self.read_results.pop(0)

    def writeStream(self, stream, buffers, count, **kwargs):
        if self.write_delays:
            self.clock.now += self.write_delays.pop(0)
        accepted = min(count, self.write_limit) if self.write_limit else count
        self.writes.append((buffers[0][:accepted].copy(), self.clock.now, kwargs["timeoutUs"]))
        return SimpleNamespace(ret=accepted)

    def readStreamStatus(self, stream, **kwargs):
        self.status_calls.append((stream, kwargs["timeoutUs"]))
        self.clock.now += self.status_delay
        result = self.status_results.pop(0) if self.status_results else -1
        if isinstance(result, Exception):
            raise result
        return SimpleNamespace(ret=result)


@pytest.fixture
def radio(monkeypatch):
    clock = Clock()
    driver = Driver(clock)
    api = SimpleNamespace(
        Device=lambda args: driver,
        SOAPY_SDR_RX=1,
        SOAPY_SDR_TX=2,
        SOAPY_SDR_CF32="CF32",
        SOAPY_SDR_HAS_TIME=1,
        SOAPY_SDR_END_BURST=2,
        SOAPY_SDR_END_ABRUPT=4,
        SOAPY_SDR_TIMEOUT=-1,
        SOAPY_SDR_NOT_SUPPORTED=-5,
        SOAPY_SDR_UNDERFLOW=-7,
    )
    monkeypatch.setattr(transport, "soapy_module", lambda: api)
    monkeypatch.setattr(transport.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(transport.time, "sleep", clock.sleep)
    instance = transport.HackRFRadio({"driver": "hackrf"})
    yield instance, driver, clock
    instance.close()


def received(count=4, *, flags=0, time_ns=0):
    return SimpleNamespace(ret=count, flags=flags, timeNs=time_ns)


def test_receive_only_never_configures_or_opens_a_transmitter(monkeypatch):
    class ReceiverDriver(Driver):
        def setSampleRate(self, direction, channel, rate):
            assert direction == 1
            super().setSampleRate(direction, channel, rate)

        def getSampleRate(self, direction, channel):
            assert direction == 1
            return super().getSampleRate(direction, channel)

        def setFrequency(self, direction, *args):
            assert direction == 1

        def listGains(self, direction, *args):
            assert direction == 1
            return super().listGains(direction, *args)

        def setGain(self, direction, *args):
            assert direction == 1

        def setupStream(self, direction, *args):
            assert direction == 1
            return super().setupStream(direction, *args)

    driver = ReceiverDriver(Clock())
    api = SimpleNamespace(
        Device=lambda args: driver,
        SOAPY_SDR_RX=1,
        SOAPY_SDR_TX=2,
        SOAPY_SDR_CF32="CF32",
    )
    monkeypatch.setattr(transport, "soapy_module", lambda: api)
    with transport.HackRFRadio({"driver": "hackrf"}, receive_only=True) as instance:
        assert instance.receive_only is True
        # Even malformed TX input must be rejected before any native TX call.
        with pytest.raises(BackendError, match="receive-only"):
            instance.transmit_iq(None, 0)
        instance.start_receive()
        driver.read_results = [received()]
        assert instance.read_into(np.empty(4, dtype=np.complex64)) == 4
        assert not driver.writes
    assert driver.closed == [1]


def test_rx_detects_one_missing_sample_and_requires_a_new_epoch(radio):
    instance, driver, _ = radio
    instance.start_receive()
    # Four samples at 8 Msps occupy 500 ns; the second chunk has a 125 ns gap.
    driver.read_results = [received(flags=1, time_ns=1000), received(flags=1, time_ns=1625)]
    output = np.empty(4, dtype=np.complex64)
    assert instance.read_into(output) == 4
    with pytest.raises(BackendError, match="timestamp discontinuity"):
        instance.read_into(output)
    assert instance.samples_read == 4
    with pytest.raises(BackendError, match="Restart RX"):
        instance.read_into(output)
    instance.stop_receive()
    instance.start_receive()
    driver.read_results = [received(flags=1, time_ns=0)]
    assert instance.read_into(output) == 4
    assert instance.epoch == 2


def test_timestamp_continuity_spans_chunks_without_timestamp_tags(radio):
    instance, driver, _ = radio
    instance.start_receive()
    driver.read_results = [
        received(flags=1, time_ns=1000),
        received(),
        received(flags=1, time_ns=2000),
    ]
    for _ in range(3):
        assert instance.read_into(np.empty(4, dtype=np.complex64)) == 4


@pytest.mark.parametrize("flags", [2, 4])
def test_rx_rejects_reported_stream_termination(radio, flags):
    instance, driver, _ = radio
    instance.start_receive()
    driver.read_results = [received(flags=flags)]
    with pytest.raises(BackendError):
        instance.read_into(np.empty(4, dtype=np.complex64))
    assert instance.samples_read == 0


@pytest.mark.parametrize(
    "buffer",
    [
        np.empty(4, dtype=np.float64),
        np.empty((2, 2), dtype=np.complex64),
        np.empty(8, dtype=np.complex64)[::2],
        np.ndarray(4, dtype=np.complex64, buffer=bytearray(33), offset=1),
        np.empty(0, dtype=np.complex64),
        [0j, 0j],
    ],
)
def test_invalid_rx_memory_never_reaches_native_driver(radio, buffer):
    instance, driver, _ = radio
    instance.start_receive()
    with pytest.raises(ValueError, match="buffer"):
        instance.read_into(buffer)
    assert driver.read_calls == 0


def test_readonly_rx_memory_never_reaches_native_driver(radio):
    instance, driver, _ = radio
    instance.start_receive()
    output = np.empty(4, dtype=np.complex64)
    output.flags.writeable = False
    with pytest.raises(ValueError, match="writable"):
        instance.read_into(output)
    assert driver.read_calls == 0


@pytest.mark.parametrize("mtu", [0, -1, 2.5, True])
def test_invalid_tx_mtu_closes_stream_without_writing(radio, mtu):
    instance, driver, _ = radio
    driver.mtu = mtu
    with pytest.raises(BackendError, match="MTU"):
        instance.transmit_iq(np.ones(64, dtype=np.complex64), 868_900_000)
    assert not driver.writes and driver.closed == [2]
    assert instance.tx_stream is None


def test_tx_drain_starts_after_delayed_final_write_and_preserves_partial_writes(radio):
    instance, driver, clock = radio
    driver.activate_delay = 0.2
    driver.write_delays = [0.4]
    driver.write_limit = driver.mtu // 2
    iq = np.ones(64, dtype=np.complex64)
    result = instance.transmit_iq(iq, 868_900_000)
    expected_drain = (19 * 131_072 + 16_384) / 8_000_000 + 0.05
    assert clock.sleeps == pytest.approx([expected_drain])
    assert driver.deactivated[-1][1] - driver.writes[-1][1] == pytest.approx(expected_drain)
    written = np.concatenate([entry[0] for entry in driver.writes])
    np.testing.assert_allclose(written[:64], 0.2 * iq)
    assert not written[64:].any()
    assert len(written) == result["samples"]
    assert result["timing"] == "host_best_effort"
    assert result["host_writes_finished"] == driver.writes[-1][1]
    assert result["host_finished"] == driver.deactivated[-1][1]


def test_tx_prepares_array_before_waiting_for_activation(radio, monkeypatch):
    instance, driver, clock = radio
    zeros = transport.np.zeros

    def prepare(*args, **kwargs):
        clock.now += 0.015
        return zeros(*args, **kwargs)

    monkeypatch.setattr(transport.np, "zeros", prepare)
    observation = instance.transmit_iq(np.ones(64, np.complex64), 868_900_000, start_at=10.1)
    assert observation["status"] == "completed"
    assert driver.activated == [(2, 10.1)]
    assert clock.sleeps[0] == pytest.approx(0.070)
    assert observation["prepare_seconds"] == pytest.approx(0.015)
    assert observation["mtu_padding_seconds"] == pytest.approx(0.015)
    assert observation["host_start_delta_seconds"] == pytest.approx(0)


def test_async_tx_status_distinguishes_startup_writing_and_finished_silence(radio):
    instance, driver, _ = radio
    # This short padded waveform needs seven writes. Notifications are latched
    # by the driver independently of their successful return counts.
    driver.status_results = [-7, -7, *([-1] * 6), -1, -7]
    result = instance.transmit_iq(np.ones(64, np.complex64), 868_900_000)
    status = result["stream_status"]
    assert result["status"] == "completed"
    assert status["available"] is True
    assert status["phases"]["startup"]["underflows"] == 1
    assert status["phases"]["startup"]["first_underflow"]["samples_written"] == 0
    assert status["phases"]["writing"]["underflows"] == 1
    assert status["phases"]["writing"]["first_underflow"]["samples_written"] == driver.mtu
    assert status["phases"]["end_silence"]["underflows"] == 1
    assert all(timeout == 0 for _, timeout in driver.status_calls)
    assert status["polls"] == len(driver.writes) + 3


@pytest.mark.parametrize("unavailable", [-5, RuntimeError("optional status API unavailable")])
def test_optional_tx_status_failure_does_not_interrupt_or_retry_radio(radio, unavailable):
    instance, driver, _ = radio
    driver.status_results = [unavailable]
    result = instance.transmit_iq(np.ones(64, np.complex64), 868_900_000)
    assert result["status"] == "completed"
    assert result["stream_status"]["available"] is False
    assert len(driver.status_calls) == 1
    assert len(driver.activated) == 1
    assert result["samples_written"] == result["samples"]


def test_tx_diagnostics_are_bounded_and_expose_inter_write_scheduling_gaps(radio):
    instance, driver, _ = radio
    driver.write_limit = driver.mtu // 64
    driver.status_delay = 0.0001
    result = instance.transmit_iq(np.ones(64, np.complex64), 868_900_000)
    assert len(driver.writes) > 400
    assert len(result["stream_status"]["phases"]) == 4
    assert all(len(summary) <= 7 for summary in result["stream_status"]["phases"].values())
    assert result["host_first_write_started"] - result["host_activated"] == pytest.approx(0.0001)
    assert result["host_first_write_finished"] == driver.writes[0][1]
    assert result["max_inter_write_gap_seconds"] == pytest.approx(0.0001)
    assert result["host_writes_finished"] == driver.writes[-1][1]


@pytest.mark.parametrize("partial_writes", [False, True])
def test_prepared_large_burst_keeps_iq_and_does_no_full_array_work_before_activation(
    radio, monkeypatch, partial_writes
):
    instance, driver, clock = radio
    iq = np.full(3 * driver.mtu + 17, 3 + 4j, dtype=np.complex64)
    instance.start_receive()
    original_zeros = np.zeros

    def slow_preparation(*args, **kwargs):
        clock.now += 0.25
        return original_zeros(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(transport.np, "zeros", slow_preparation)
        prepared = instance.prepare_iq(iq)
    assert instance.receiving and driver.activated == [(1, 10.0)]
    assert prepared.prepare_seconds == pytest.approx(0.25)
    assert prepared.source_samples == len(iq)
    with pytest.raises(ValueError):
        prepared.samples[0] = 0
    with pytest.raises(ValueError):
        prepared.samples.setflags(write=True)
    iq[:] = 0  # A caller retaining its input cannot change the queued burst.
    instance.stop_receive()
    clock.now = 11.0
    driver.write_limit = driver.mtu // 3 if partial_writes else None
    padded_sizes = []

    def final_buffer(size, **kwargs):
        assert size <= driver.mtu
        padded_sizes.append(size)
        clock.now += 0.002
        return original_zeros(size, **kwargs)

    def no_full_array_work(*args, **kwargs):
        pytest.fail("Prepared IQ must not be rescanned or normalized after stopping RX")

    with monkeypatch.context() as patch:
        patch.setattr(transport.np, "zeros", final_buffer)
        for name in ("asarray", "isfinite", "abs", "max", "multiply"):
            patch.setattr(transport.np, name, no_full_array_work)
        observation = instance.transmit_iq(prepared, 868_900_000, start_at=11.1)
    assert padded_sizes == [driver.mtu]
    assert driver.activated[-1] == (2, 11.1)
    written = np.concatenate([entry[0] for entry in driver.writes])
    np.testing.assert_allclose(written[: len(iq)], 0.12 + 0.16j)
    assert not written[len(iq) :].any()
    assert len(written) == observation["samples"]
    assert len(written) >= len(iq) + 0.1 * instance.sample_rate
    assert observation["prepared_in_advance"]
    assert observation["prepare_seconds"] == pytest.approx(0.25)
    assert observation["prepare_advance_seconds"] == pytest.approx(0.75)
    assert observation["pre_activation_setup_seconds"] == pytest.approx(0.002)


def test_prepared_iq_from_another_sample_rate_is_rejected_before_driver_calls(radio):
    instance, driver, _ = radio
    prepared = transport.PreparedIQ(np.ones(64, np.complex64), 4_000_000)
    with pytest.raises(ValueError, match="sample rate"):
        instance.transmit_iq(prepared, 868_900_000)
    assert not driver.activated and not driver.closed and not driver.writes


@pytest.mark.parametrize("already_late", [False, True])
def test_late_activation_is_rejected_even_after_sleep_returns(radio, monkeypatch, already_late):
    instance, driver, clock = radio
    target = 9.97 if already_late else 10.1

    def delayed_wakeup(seconds):
        clock.now += seconds + 0.03

    monkeypatch.setattr(transport.time, "sleep", delayed_wakeup)
    result = instance.transmit_iq(np.ones(64, np.complex64), 868_900_000, start_at=target)
    assert result["status"] == "missed"
    assert result["lateness"] == pytest.approx(0.03)
    assert not driver.activated and not driver.writes
    assert driver.closed == [2] and instance.tx_stream is None
    assert "host_finished" in result


def test_cancel_during_wait_closes_unactivated_stream(radio):
    instance, driver, _ = radio

    class Stop:
        stopped = False

        def wait(self, seconds):
            assert seconds > 0
            self.stopped = True

        def is_set(self):
            return self.stopped

    result = instance.transmit_iq(np.ones(64, np.complex64), 868_900_000, start_at=10.1, stop_event=Stop())
    assert result["status"] == "cancelled"
    assert not driver.activated and not driver.writes
    assert driver.closed == [2] and instance.tx_stream is None


def test_slow_tx_write_reports_failure_and_releases_the_stream(radio):
    instance, driver, clock = radio
    driver.write_delays = [2.0]
    with pytest.raises(BackendError, match="deadline"):
        instance.transmit_iq(np.ones(64, dtype=np.complex64), 868_900_000)
    assert len(driver.writes) == 1
    assert driver.closed == [2] and driver.deactivated
    assert instance.tx_stream is None and not clock.sleeps
    diagnostic = instance.last_tx_observation
    assert diagnostic["write_calls"] == 1
    assert diagnostic["samples_written"] == driver.mtu
    assert "deadline" in diagnostic["error"]
    assert diagnostic["max_write_seconds"] == pytest.approx(2)


def test_rx_diagnostics_keep_host_delays_and_driver_failure_without_querying_usb(radio, monkeypatch):
    instance, driver, clock = radio

    def delayed(method, seconds):
        def call(*args, **kwargs):
            clock.now += seconds
            return method(*args, **kwargs)

        return call

    monkeypatch.setattr(driver, "setFrequency", delayed(driver.setFrequency, 0.01))
    monkeypatch.setattr(driver, "setupStream", delayed(driver.setupStream, 0.02))
    monkeypatch.setattr(driver, "readStream", delayed(driver.readStream, 0.005))
    monkeypatch.setattr(driver, "deactivateStream", delayed(driver.deactivateStream, 0.03))
    monkeypatch.setattr(driver, "closeStream", delayed(driver.closeStream, 0.04))
    driver.activate_delay = 0.03
    instance.start_receive()
    driver.read_results = [received(), received(), received(-4)]
    output = np.empty(4, dtype=np.complex64)
    instance.read_into(output)
    clock.now += 0.2
    instance.read_into(output)
    with pytest.raises(BackendError, match="-4"):
        instance.read_into(output)
    instance.stop_receive()

    before = driver.read_calls
    observation = instance.rx_observation()
    assert driver.read_calls == before
    assert observation["samples_read"] == 8 and observation["read_calls"] == 3
    assert observation["failed"] and not observation["receiving"]
    assert observation["host_first_read"] < observation["host_last_read"]
    assert observation["max_host_read_gap_seconds"] == pytest.approx(0.205)
    assert observation["max_driver_read_seconds"] == pytest.approx(0.005)
    assert observation["last_fault"]["driver_result"] == {"ret": -4, "flags": 0}
    assert observation["last_fault"]["samples_read"] == 8
    assert observation["start"]["set_frequency_seconds"] == pytest.approx(0.01)
    assert observation["start"]["setup_stream_seconds"] == pytest.approx(0.02)
    assert observation["start"]["activate_seconds"] == pytest.approx(0.03)
    assert observation["stop"]["elapsed_seconds"] == pytest.approx(0.07)
    observation["start"]["host_entered"] = -1
    assert instance.last_rx_start["host_entered"] == 10


def test_tx_diagnostics_measure_setup_activation_writes_and_queue_drain(radio, monkeypatch):
    instance, driver, clock = radio

    def tune(*args):
        clock.now += 0.01

    def setup(direction, *args):
        clock.now += 0.02
        return direction

    monkeypatch.setattr(driver, "setFrequency", tune)
    monkeypatch.setattr(driver, "setupStream", setup)
    driver.activate_delay = 0.03
    driver.write_delays = [0.04]
    observation = instance.transmit_iq(np.ones(64, np.complex64), 868_900_000)
    assert observation["set_frequency_seconds"] == pytest.approx(0.01)
    assert observation["setup_stream_seconds"] == pytest.approx(0.02)
    assert observation["activate_seconds"] == pytest.approx(0.03)
    assert observation["max_write_seconds"] == pytest.approx(0.04)
    assert observation["write_seconds"] == pytest.approx(0.04)
    assert observation["write_calls"] == len(driver.writes)
    assert observation["samples_written"] == observation["samples"]
    assert clock.sleeps == pytest.approx([(19 * driver.mtu + 16_384) / driver.rate + 0.05])


@pytest.mark.parametrize("advertised,opted_in", [(False, False), (False, True), (True, False), (True, True)])
def test_host_scheduling_requires_backend_capability_and_explicit_opt_in(advertised, opted_in):
    sent = []
    backend = SimpleNamespace(
        capabilities=RadioCapabilities(transmit=True, host_scheduled_transmit=advertised),
        now=lambda: 0,
        transmit=sent.append,
    )
    gateway = Gateway(backend, lambda packet: None, allow_host_timing=opted_in)
    transmission = Transmission(b"opaque downlink", RU864.rx2, 1)
    if advertised and opted_in:
        gateway.schedule(transmission)
        assert sent == [transmission]
    else:
        with pytest.raises(ScheduleError, match="TIMED_TX_UNSUPPORTED"):
            gateway.schedule(transmission)
        assert not sent
