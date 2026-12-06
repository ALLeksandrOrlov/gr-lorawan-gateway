"""Schedule opaque server packets without holding device keys or MAC state.

The reactor owns scheduling and network state. A dedicated worker owns USB. A UDP acknowledgement reports admission
to that queue; a separate event reports what the radio actually did. Neither
event means that the end device received or applied an application command.
"""

import asyncio
import hashlib
import math
import time
from concurrent.futures import ThreadPoolExecutor

from ..forwarder import DownlinkRejected
from .ports import AsyncRadioPort, BurstEncoder, PacketForwarder, RadioPort
from .scheduler import JITQueue, ServiceLimits


class GatewayService:
    """Bridge a receiver and transmitter to the Semtech packet interface.

    The radio port supplies time, reception and transmission. A separate
    encoder prepares samples. The asyncio application delegates physical I/O
    through an AsyncRadioPort while this object owns admission and completion.
    The deterministic step method drives the same operations in laboratory tests.
    """

    def __init__(
        self,
        radio: RadioPort,
        forwarder: PacketForwarder,
        emit,
        limits=None,
        *,
        prepare_executor=None,
        encoder: BurstEncoder | None = None,
    ):
        self.radio = radio
        self.encoder = encoder if encoder is not None else radio
        self.forwarder = forwarder
        self.emit = emit
        self.limits = limits or ServiceLimits()
        self.queue = JITQueue(self.limits)
        self._owns_executor = prepare_executor is None
        self._executor = prepare_executor or ThreadPoolExecutor(max_workers=1, thread_name_prefix="waveform")
        self.accepted = 0
        self.transmitted = 0
        self.received = 0
        self._next_status = 0.0

    def _reject(self, request, error, reason=None):
        self.forwarder.acknowledge_downlink(request, error)
        self.emit("downlink_rejected", token=request.token.hex(), error=error, reason=reason)

    @property
    def pending(self):
        return self.queue.pending

    @property
    def preparing(self):
        return self.queue.preparing

    def schedule(self, request):
        """Reserve airtime, then prepare without blocking accepted transmissions."""
        try:
            item = self.queue.reserve(request, self.radio.now())
        except DownlinkRejected as exc:
            self._reject(request, exc.error, str(exc))
            return
        try:
            item.future = self._executor.submit(self.encoder.prepare, request.payload, request.profile)
        except RuntimeError as exc:
            self.queue.discard(item)
            self._reject(request, "INTERNAL_ERROR", str(exc))
            return
        self.finish_preparations()

    def finish_preparations(self):
        """Collect waveforms without making accepted TX wait for later encoding.

        The encoder worker only builds sample arrays. Its results are collected
        by the reactor, which also owns queue decisions and acknowledgements.
        """
        self.queue.reap_discarded()
        for item in self.preparing:
            if item.future.done():
                self._finish_preparation(item)
            elif self.radio.now() + self.limits.rx_to_tx > item.transmission.start_time:
                self.queue.discard(item)
                self._reject(item.request, "TOO_LATE", "Waveform preparation deadline")

    def _finish_preparation(self, preparation):
        request, tx = preparation.request, preparation.transmission
        start = tx.start_time
        try:
            prepared = preparation.future.result()
            self.queue.mark_ready(preparation, prepared, self.radio.now())
        except DownlinkRejected as exc:
            self.queue.discard(preparation)
            self._reject(request, exc.error, str(exc))
            return
        except (ValueError, RuntimeError, OSError) as exc:
            self.queue.discard(preparation)
            self._reject(request, "INTERNAL_ERROR", str(exc))
            return
        finished = self.radio.now()
        item = preparation
        self.accepted += 1
        self.forwarder.acknowledge_downlink(request)
        self.emit(
            "downlink_accepted",
            token=item.token,
            start=start,
            end=tx.end_time,
            frequency=tx.profile.frequency,
            sf=tx.profile.sf,
            bytes=len(tx.payload),
            payload_sha256=hashlib.sha256(tx.payload).hexdigest(),
            bandwidth=tx.profile.bandwidth,
            preamble=tx.profile.preamble,
            inverted=tx.profile.inverted,
            crc=tx.profile.crc,
            requested_power_dbm=request.power_dbm,
            prepare_seconds=finished - preparation.began,
            remaining_lead=start - finished,
            acknowledgement="queue_admission",
        )

    def transmit_due(self):
        """Execute one due reservation; a missed window must not cause a late burst."""
        was_due = bool(self.pending and self.radio.now() >= self.pending[0].start - self.limits.rx_to_tx)
        item = self.take_due()
        if item is None:
            return was_due
        try:
            observation = self.radio.transmit(item.prepared, item.transmission)
        except (RuntimeError, OSError) as exc:
            self.emit("tx_failed", token=item.token, requested=item.start, reason=str(exc))
            raise
        self.complete_transmission(item, observation)
        return True

    def take_due(self):
        """Discard expired windows before handing a burst to the radio owner."""
        item = self.queue.take_due(self.radio.now())
        if item is None:
            return None
        lateness = self.radio.now() - item.start
        if lateness > self.limits.maximum_lateness:
            self.queue.finish_transmission(item, self.radio.now())
            self.emit("tx_missed", token=item.token, lateness=lateness, requested=item.start)
            return None
        return item

    def complete_transmission(self, item, observation):
        self.queue.finish_transmission(item, self.radio.now())
        status = observation.get("status", "unknown")
        if status == "completed":
            self.transmitted += 1
        self.emit(f"tx_{status}", token=item.token, requested=item.start, observation=observation)

    def step(self):
        """Prioritize accepted transmit windows, then drain bounded input queues."""
        if self.transmit_due():
            return
        self.finish_preparations()
        if self.transmit_due():
            return
        self.forward_uplinks(self.radio.receive())
        self.poll_network()

    def forward_uplinks(self, packets):
        for packet in packets:
            self.forwarder.send_uplink(packet)
            self.received += 1
            self.emit(
                "uplink",
                frequency=packet.profile.frequency,
                sf=packet.profile.sf,
                bytes=len(packet.payload),
                payload=packet.payload.hex(),
                end_time=packet.end_time,
                rssi=packet.rssi,
                snr=packet.snr,
            )

    def poll_network(self):
        for request in self.forwarder.poll(timeout=0):
            self.schedule(request)
        if self.radio.now() >= self._next_status:
            self.forwarder.send_status(tx_count=self.transmitted)
            self._next_status = self.radio.now() + 30

    async def run_async(self, radio: AsyncRadioPort, stopped, duration=None):
        """Run network and radio tasks together with explicit ownership.

        Network acknowledgements remain responsive throughout blocking radio
        transitions. Only this reactor mutates reservations and counters.
        """
        if duration is not None and (not math.isfinite(duration) or duration <= 0):
            raise ValueError("Duration must be a finite positive number of seconds")
        deadline = math.inf if duration is None else time.monotonic() + duration

        def running():
            return not stopped.is_set() and time.monotonic() < deadline

        async def network():
            while running():
                self.finish_preparations()
                self.poll_network()
                await asyncio.sleep(0.005)

        async def physical():
            while running():
                item = self.take_due()
                if item is None:
                    self.forward_uplinks(await radio.receive())
                    await asyncio.sleep(0.002)
                    continue
                try:
                    observation = await radio.transmit(item.prepared, item.transmission)
                except (RuntimeError, OSError) as exc:
                    self.emit("tx_failed", token=item.token, requested=item.start, reason=str(exc))
                    raise
                self.complete_transmission(item, observation)

        self.emit(
            "gateway_ready",
            timing="host_best_effort",
            hardware_timestamps=False,
            execution="asyncio",
            radio_owner="dedicated_thread",
        )
        try:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(network(), name="gateway-network")
                tasks.create_task(physical(), name="gateway-radio")
        except BaseException as exc:
            stopped.set()
            self.emit("gateway_error", error_type=type(exc).__name__, reason=str(exc))
            raise
        finally:
            stopped.set()
            self.close()

    def close(self):
        """Reject undecided requests and wait for the finite encoder worker."""
        cancelled = len(self.pending) + len(self.preparing)
        try:
            for item in self.preparing:
                self._reject(item.request, "TOO_LATE", "Gateway stopped during preparation")
        finally:
            self.queue.clear()
            if self._owns_executor:
                self._executor.shutdown(wait=True, cancel_futures=True)
        self.emit(
            "gateway_stopped",
            uplinks=self.received,
            accepted=self.accepted,
            transmitted=self.transmitted,
            cancelled=cancelled,
        )

    def run(self, stopped, duration=None):
        """Run until cancellation or a finite observation period, without RF retries."""
        if duration is not None and (not math.isfinite(duration) or duration <= 0):
            raise ValueError("Duration must be a finite positive number of seconds")
        deadline = math.inf if duration is None else time.monotonic() + duration
        self.emit("gateway_ready", timing="host_best_effort", hardware_timestamps=False)
        try:
            while not stopped.is_set() and time.monotonic() < deadline:
                self.step()
                stopped.wait(0.005)
        except BaseException as exc:
            self.emit("gateway_error", error_type=type(exc).__name__, reason=str(exc))
            raise
        finally:
            self.close()
