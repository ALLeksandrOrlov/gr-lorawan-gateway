"""Executable A/B/C device models sharing the same LoRaWAN wire codec.

Receive windows model preamble-start eligibility with a configurable tolerance.
The radio can stay on to receive a packet longer than that tolerance.
"""

from dataclasses import dataclass, field

from .. import lorawan as mac
from ..beacon import BEACON_PERIOD, BEACONLESS_LIMIT, decode_beacon, ping_slots
from ..radio import BEACON, PING, RX2, RadioProfile, Transmission, rx1


@dataclass
class Device:
    name: str
    device_class: str
    dev_eui: int
    app_eui: int
    app_key: bytes
    profile: RadioProfile = field(default_factory=RadioProfile)
    periodicity: int = 5
    window_tolerance: float = 0.020
    session: mac.Session | None = None
    dev_nonce: int = -1
    app_nonce: int = -1
    up_counter: int = 0
    down_counter: int = -1
    last_tx: Transmission | None = None
    joining: bool = False
    windows_closed: bool = False
    ping_acknowledged: bool = False
    beacon_time: int | None = None
    beacon_start: float | None = None
    received: list = field(default_factory=list)
    busy_until: float = 0.0

    def __post_init__(self):
        if self.device_class not in ("A", "B", "C"):
            raise ValueError("Device class must be A, B, or C")
        if not 0 <= self.periodicity <= 7:
            raise ValueError("Invalid periodicity")

    def _transmission(self, payload, now):
        if now < self.busy_until:
            raise ValueError("Device radio is busy")
        tx = Transmission(payload, self.profile, now)
        self.last_tx = tx
        self.windows_closed = False
        self.busy_until = tx.end_time
        return tx

    def join(self, now):
        if self.dev_nonce >= 65535:
            raise ValueError("DevNonce exhausted")
        self.dev_nonce += 1
        self.joining = True
        self.ping_acknowledged = False
        self.beacon_time = None
        return self._transmission(
            mac.join_request(self.app_key, self.app_eui, self.dev_eui, self.dev_nonce), now
        )

    def uplink(self, payload, now, *, options=b"", port=1):
        if self.session is None or self.joining:
            raise ValueError("Device must join first")
        packet = mac.data_frame(
            self.session,
            self.up_counter,
            payload,
            options=options,
            port=port,
            class_b=self.device_class == "B" and self.ping_acknowledged and self.beacon_time is not None,
        )
        tx = self._transmission(packet, now)
        self.up_counter += 1
        return tx

    def request_ping_slots(self, now):
        if self.device_class != "B":
            raise ValueError("Only Class B requests ping slots")
        return self.uplink(b"", now, options=bytes([0x10, self.periodicity]), port=None)

    def receive_slot(self, profile: RadioProfile, start: float) -> str | None:
        if start < self.busy_until:
            return None
        if profile == BEACON and self.device_class == "B" and self.session and not self.joining:
            # Initial acquisition is continuously listening in this lab.
            return "BEACON"
        if self.last_tx and not self.windows_closed:
            delay = 5 if self.joining else 1
            first = self.last_tx.end_time + delay
            if abs(start - first) <= self.window_tolerance:
                return "RX1" if profile == rx1(self.last_tx.profile) else None
            if abs(start - (first + 1)) <= self.window_tolerance:
                return "RX2" if profile == RX2 else None
        if self.joining or self.session is None:
            return None
        if self.device_class == "C" and profile == RX2:
            return "RXC"
        if (
            self.device_class == "B"
            and self.ping_acknowledged
            and self.beacon_time is not None
            and 0 <= start - self.beacon_start < BEACONLESS_LIMIT
        ):
            periods = int((start - self.beacon_start) // BEACON_PERIOD)
            time = self.beacon_time + periods * BEACON_PERIOD
            origin = self.beacon_start + periods * BEACON_PERIOD
            if profile == PING and any(
                abs(start - slot) <= self.window_tolerance
                for slot in ping_slots(time, self.session.address, self.periodicity, origin)
            ):
                return "PING"
        return None

    def receive(self, payload, profile, start):
        slot = self.receive_slot(profile, start)
        if slot is None:
            return None
        if slot == "BEACON":
            time = decode_beacon(payload)
            if self.beacon_time is not None and time <= self.beacon_time:
                raise ValueError("Stale beacon")
            self.beacon_time, self.beacon_start = time, start
        elif self.joining:
            session, nonce = mac.read_join_accept(self.app_key, payload, self.dev_nonce)
            if nonce <= self.app_nonce:
                raise ValueError("Replayed JoinAccept")
            self.session, self.app_nonce = session, nonce
            self.up_counter, self.down_counter = 0, -1
            self.joining = False
            self.windows_closed = True
        else:
            data = mac.read_data(self.session, payload, self.down_counter, downlink=True)
            if data.options not in (b"", b"\x10"):
                raise ValueError("Unsupported MAC command")
            self.down_counter = data.counter
            if data.options == b"\x10" and self.device_class == "B":
                self.ping_acknowledged = True
            self.received.append({"slot": slot, "payload": data.payload.hex(), "counter": data.counter})
            if slot in ("RX1", "RX2"):
                self.windows_closed = True
        self.busy_until = start + profile.airtime(len(payload))
        return slot
