"""Bounded JIT scheduling for timestamped and immediate LoRa downlinks.

The scheduling rules follow Semtech's jitqueue.c at sx1302_hal commit
4b42025d1751e04632c0b04160e0d29dbbb222a5. SDR turnaround replaces the hardware
concentrator's fixed guards. Class C requests search the earliest free gap.
Reservations cover waveform preparation, queue admission and radio execution.
"""

import math
from concurrent.futures import Future
from dataclasses import dataclass
from enum import Enum, auto

from ..forwarder import Downlink, DownlinkRejected
from ..radio import Transmission
from .ports import PreparedBurst


@dataclass(frozen=True)
class ServiceLimits:
    """Bounds in seconds and bytes for a half-duplex host-scheduled radio."""

    minimum_lead: float = 0.3
    immediate_lead: float = 1.0
    maximum_lead: float = 15.0
    rx_to_tx: float = 0.1
    tx_to_rx: float = 0.3
    maximum_lateness: float = 0.020
    max_pending: int = 4
    max_prepared_bytes: int = 256_000_000
    collision_margin: float = 0.001

    def __post_init__(self):
        for name in (
            "minimum_lead",
            "immediate_lead",
            "maximum_lead",
            "rx_to_tx",
            "tx_to_rx",
            "maximum_lateness",
            "collision_margin",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"{name} must be a finite number of seconds")
            if value < 0:
                raise ValueError(f"{name} must be nonnegative")
        if not self.rx_to_tx <= self.minimum_lead <= self.immediate_lead <= self.maximum_lead:
            raise ValueError("Lead times must cover radio preparation and turnaround")
        for name in ("max_pending", "max_prepared_bytes"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")


class BurstState(Enum):
    PREPARING = auto()
    READY = auto()
    TRANSMITTING = auto()
    DISCARDED = auto()


@dataclass(eq=False)
class ScheduledBurst:
    """One reservation whose lifetime includes an uncancellable encoder job."""

    request: Downlink
    transmission: Transmission
    began: float
    state: BurstState = BurstState.PREPARING
    future: Future[PreparedBurst] | None = None
    prepared: PreparedBurst | None = None

    @property
    def start(self) -> float:
        return self.transmission.start_time

    @property
    def token(self) -> str:
        return self.request.token.hex()


class JITQueue:
    """Reserve half-duplex airtime and keep jobs within a fixed capacity.

    Only the runtime's owning thread mutates this queue. Encoding futures do
    not call it. A timed-out running encoder retains a capacity slot until it
    finishes, preventing an unbounded backlog behind the single worker.
    """

    def __init__(self, limits: ServiceLimits):
        self.limits = limits
        self._items: list[ScheduledBurst] = []
        self._occupied_until = 0.0

    @property
    def pending(self) -> tuple[ScheduledBurst, ...]:
        return self._with_state(BurstState.READY)

    @property
    def preparing(self) -> tuple[ScheduledBurst, ...]:
        return self._with_state(BurstState.PREPARING)

    def _with_state(self, state: BurstState) -> tuple[ScheduledBurst, ...]:
        return tuple(
            sorted((item for item in self._items if item.state == state), key=lambda item: item.start)
        )

    def _reservations(self) -> list[ScheduledBurst]:
        return sorted(
            (item for item in self._items if item.state != BurstState.DISCARDED), key=lambda item: item.start
        )

    def _earliest_start(self, request: Downlink, now: float) -> float:
        """Find a gap including RX/TX setup and return-to-RX time."""
        limits = self.limits
        start = max(now + limits.immediate_lead, self._occupied_until + limits.rx_to_tx)
        duration = request.profile.airtime(len(request.payload))
        guard = limits.rx_to_tx + limits.tx_to_rx + limits.collision_margin
        for item in self._reservations():
            if start + duration + guard <= item.start:
                break
            if start < item.transmission.end_time + guard:
                start = item.transmission.end_time + guard
        return start

    def reserve(self, request: Downlink, now: float) -> ScheduledBurst:
        self.reap_discarded()
        start = request.start_time
        if start is None:
            start = self._earliest_start(request, now)
        tx = Transmission(request.payload, request.profile, start)
        lead = start - now
        if lead < self.limits.minimum_lead:
            raise DownlinkRejected("TOO_LATE", "Insufficient preparation lead")
        if lead > self.limits.maximum_lead:
            raise DownlinkRejected("TOO_EARLY", "Scheduling horizon exceeded")
        if len(self._items) >= self.limits.max_pending:
            raise DownlinkRejected("COLLISION_PACKET", "JIT queue is full")
        if start - self.limits.rx_to_tx < self._occupied_until:
            raise DownlinkRejected("COLLISION_PACKET", "Radio turnaround is still reserved")
        guard = self.limits.rx_to_tx + self.limits.tx_to_rx + self.limits.collision_margin
        for item in self._reservations():
            other = item.transmission
            if start < other.end_time + guard and tx.end_time + guard > other.start_time:
                raise DownlinkRejected("COLLISION_PACKET", "Transmit reservations overlap")
        item = ScheduledBurst(request, tx, now)
        self._items.append(item)
        return item

    def mark_ready(self, item: ScheduledBurst, prepared: PreparedBurst, now: float):
        if now + self.limits.rx_to_tx > item.start:
            raise DownlinkRejected("TOO_LATE", "Waveform preparation exhausted the lead time")
        used = sum(entry.prepared.nbytes for entry in self._items if entry.prepared is not None)
        if used + prepared.nbytes > self.limits.max_prepared_bytes:
            raise DownlinkRejected("COLLISION_PACKET", "Prepared waveform memory limit")
        item.prepared = prepared
        item.state = BurstState.READY

    def discard(self, item: ScheduledBurst):
        """Release airtime immediately and retain only a still-running job."""
        item.state = BurstState.DISCARDED
        if item.future is None or item.future.cancel() or item.future.done():
            self._items.remove(item)

    def reap_discarded(self):
        self._items[:] = [
            item for item in self._items if item.state != BurstState.DISCARDED or not item.future.done()
        ]

    def take_due(self, now: float) -> ScheduledBurst | None:
        pending = self.pending
        if not pending or now < pending[0].start - self.limits.rx_to_tx:
            return None
        item = pending[0]
        item.state = BurstState.TRANSMITTING
        self._occupied_until = (
            item.transmission.end_time + self.limits.tx_to_rx + self.limits.collision_margin
        )
        return item

    def finish_transmission(self, item: ScheduledBurst, now: float):
        self._items.remove(item)
        self._occupied_until = max(self._occupied_until, now)

    def clear(self):
        for item in self._items:
            if item.future is not None:
                item.future.cancel()
        self._items.clear()
