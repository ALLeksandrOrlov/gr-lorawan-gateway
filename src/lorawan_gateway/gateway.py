"""Gateway code shared across backends. No device keys or LoRaWAN MAC here."""

import math

from .backends.base import RadioBackend
from .radio import ReceivedPacket, Transmission


class ScheduleError(ValueError):
    pass


class Gateway:
    def __init__(self, radio: RadioBackend, on_uplink, *, min_lead_time=None, allow_host_timing=False):
        self.radio = radio
        self.on_uplink = on_uplink
        # USB radios without hardware time require an explicit experimental
        # opt-in. Their host scheduling must never masquerade as timed TX.
        self.allow_host_timing = allow_host_timing
        requested_lead = 0.0 if min_lead_time is None else min_lead_time
        if not math.isfinite(requested_lead) or requested_lead < 0:
            raise ValueError("Invalid scheduling lead time")
        self.min_lead_time = max(
            radio.capabilities.min_lead_time, requested_lead, radio.capabilities.rx_to_tx
        )
        self.reservations = []
        self.received = 0
        self.dropped_during_tx = 0

    def receive(self, packet: ReceivedPacket):
        start = packet.end_time - packet.profile.airtime(len(packet.payload))
        if not self.radio.capabilities.full_duplex and any(
            start < tx.end_time + self.radio.capabilities.tx_to_rx
            and packet.end_time > tx.start_time - self.radio.capabilities.rx_to_tx
            for tx in self.reservations
        ):
            self.dropped_during_tx += 1
            return False
        self.received += 1
        self.on_uplink(packet)
        return True

    def schedule(self, tx: Transmission):
        if not self.radio.capabilities.transmit:
            raise ScheduleError("TX_UNSUPPORTED")
        if not self.radio.capabilities.timed_transmit and not (
            self.allow_host_timing and self.radio.capabilities.host_scheduled_transmit
        ):
            raise ScheduleError("TIMED_TX_UNSUPPORTED")
        if not math.isfinite(tx.start_time):
            raise ScheduleError("INVALID_TIME")
        if not tx.profile.downlink:
            raise ScheduleError("Gateway accepts downlink transmissions only")
        if tx.start_time < self.radio.now() + self.min_lead_time:
            raise ScheduleError("TOO_LATE")
        guard = self.radio.capabilities.tx_to_rx + self.radio.capabilities.rx_to_tx
        if any(
            tx.start_time < old.end_time + guard and tx.end_time + guard > old.start_time
            for old in self.reservations
        ):
            raise ScheduleError("COLLISION_PACKET")
        self.reservations.append(tx)
        try:
            self.radio.transmit(tx)
        except Exception:
            self.reservations.remove(tx)
            raise
