"""Executable A/B/C device models sharing the same LoRaWAN wire codec.

Receive windows model preamble-start eligibility with a configurable tolerance.
The radio can stay on to receive a packet longer than that tolerance.
"""

import math
from dataclasses import dataclass, field

from .. import lorawan as mac
from ..beacon import BEACON_GUARD, BEACON_PERIOD, BEACON_RESERVED, BEACONLESS_LIMIT, decode_beacon, ping_slots
from ..radio import EU433, RadioPlan, RadioProfile, Transmission
from .frontend import RadioOperation, RadioState, SingleRadio


@dataclass
class Device:
    """MAC state and listening plan for one finite, virtual-time end-device.

    ``device_class`` selects the desired operating mode. A Class B device still
    behaves as Class A until periodicity is acknowledged and a beacon supplies
    its time reference. The radio owns physical occupation; this object owns
    receive-window priority and commits only validated MAC state.
    """

    name: str
    device_class: str
    dev_eui: int
    app_eui: int
    app_key: bytes
    profile: RadioProfile | None = None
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
    ping_request_pending: bool = False
    beacon_time: int | None = None
    beacon_start: float | None = None
    received: list = field(default_factory=list)
    radio: SingleRadio = field(default_factory=SingleRadio)
    clock_drift_ppm: float = 0.0
    radio_plan: RadioPlan = field(default=EU433, kw_only=True)
    receive_delay: int = field(default=1, kw_only=True)
    _finished_receptions: set[int] = field(default_factory=set, init=False, repr=False)

    def __post_init__(self):
        if not isinstance(self.radio_plan, RadioPlan):
            raise ValueError("radio_plan must be a RadioPlan")
        if self.profile is None:
            self.profile = self.radio_plan.uplink_profile()
        if not isinstance(self.profile, RadioProfile) or self.profile.downlink:
            raise ValueError("Device requires an uplink RadioProfile")
        mac.validate_receive_delay(self.receive_delay)
        if self.device_class not in ("A", "B", "C"):
            raise ValueError("Device class must be A, B, or C")
        if not 0 <= self.periodicity <= 7:
            raise ValueError("Invalid periodicity")
        if not math.isfinite(self.window_tolerance) or self.window_tolerance <= 0:
            raise ValueError("Invalid receive window tolerance")
        if not math.isfinite(self.clock_drift_ppm) or abs(self.clock_drift_ppm) > 10000:
            raise ValueError("Clock drift must be finite and within +/-10000 ppm")

    def class_b_enabled(self, at: float) -> bool:
        """Whether this device can still follow its negotiated ping schedule."""
        return (
            self.device_class == "B"
            and self.ping_acknowledged
            and self.beacon_start is not None
            and 0 <= at - self.beacon_start < BEACONLESS_LIMIT
        )

    def _beacon_clock(self, at: float) -> tuple[float, int]:
        """Map elapsed lab seconds to the drifting device's beacon periods."""
        rate = 1 + self.clock_drift_ppm * 1e-6
        period = max(0, int((at - self.beacon_start) * rate // BEACON_PERIOD))
        return rate, period

    def _transmission(self, payload, now, *, joining=False):
        tx = Transmission(payload, self.profile, now)
        if self.last_tx and not self.windows_closed:
            delay = 6 if self.joining else self.receive_delay + 1
            if now < self.last_tx.end_time + delay + self.window_tolerance:
                raise ValueError("Previous Class A receive windows are still pending")
        if (
            self.device_class == "B"
            and self.beacon_start is not None
            and 0 <= now - self.beacon_start < BEACONLESS_LIMIT
        ):
            # Keep the whole uplink/RX1/RX2 transaction outside the beacon guard/reserved interval.
            delay = 6 if joining else self.receive_delay + 1
            end = tx.end_time + delay + self.window_tolerance
            rate, period = self._beacon_clock(now)
            for n in (period, period + 1):
                beacon = self.beacon_start + n * BEACON_PERIOD / rate
                if now < beacon + BEACON_RESERVED / rate and end > beacon - BEACON_GUARD / rate:
                    raise ValueError("Uplink overlaps Class B beacon reservation")
        self.radio.reserve(now, tx.end_time, RadioState("TX", self.profile))
        self.last_tx = tx
        self.windows_closed = False
        return tx

    def join(self, now: float) -> Transmission:
        """Create an OTAA request, advancing DevNonce only after TX is reserved."""
        if self.dev_nonce >= 65535:
            raise ValueError("DevNonce exhausted")
        nonce = self.dev_nonce + 1
        tx = self._transmission(
            mac.join_request(self.app_key, self.app_eui, self.dev_eui, nonce), now, joining=True
        )
        self.dev_nonce = nonce
        self.joining = True
        self.ping_acknowledged = False
        self.ping_request_pending = False
        self.beacon_time = None
        self.beacon_start = None
        return tx

    def uplink(self, payload: bytes, now: float, *, options=b"", port=1) -> Transmission:
        """Create one unconfirmed frame and its mandatory Class A RX windows."""
        if self.session is None or self.joining:
            raise ValueError("Device must join first")
        packet = mac.data_frame(
            self.session,
            self.up_counter,
            payload,
            options=options,
            port=port,
            class_b=self.class_b_enabled(now),
        )
        tx = self._transmission(packet, now)
        self.up_counter += 1
        return tx

    def request_ping_slots(self, now):
        """Negotiate periodicity while temporarily disabling Class B operation."""
        if self.device_class != "B":
            raise ValueError("Only Class B requests ping slots")
        acknowledged = self.ping_acknowledged
        self.ping_acknowledged = False
        try:
            tx = self.uplink(b"", now, options=bytes([0x10, self.periodicity]), port=None)
        except Exception:
            self.ping_acknowledged = acknowledged
            raise
        self.ping_request_pending = True
        return tx

    def _class_a_windows(self):
        """Receive opportunities created by the most recent uplink."""
        if self.last_tx is None or self.windows_closed:
            return ()
        first = self.last_tx.end_time + (5 if self.joining else self.receive_delay)
        return (
            (first, self.radio_plan.rx1(self.last_tx.profile), "RX1"),
            (first + 1, self.radio_plan.rx2, "RX2"),
        )

    def _window(self, at, center, profile, slot):
        begin, end = center - self.window_tolerance, center + self.window_tolerance
        if begin <= at <= end:
            return RadioState("RX", profile, slot)
        if begin - self.radio.settling_time <= at < begin:
            return RadioState("TUNING", profile, slot)
        if end < at < end + self.radio.settling_time:
            return RadioState("TUNING")
        return None

    def radio_state(self, at: float) -> RadioState:
        """Tuning selected by time/MAC state, never by the arriving packet."""
        occupied = self.radio.occupied(at)
        if occupied:
            return occupied
        for center, profile, slot in self._class_a_windows():
            state = self._window(at, center, profile, slot)
            if state:
                return state
        if self.joining or self.session is None:
            return RadioState("SLEEP")
        if self.device_class == "C":
            return RadioState("RX", self.radio_plan.rx2, "RXC")
        if self.device_class == "B":
            age = at - self.beacon_start if self.beacon_start is not None else None
            if age is None or age >= BEACONLESS_LIMIT:
                # Initial acquisition/reacquisition occupies the only receiver.
                return RadioState("RX", self.radio_plan.beacon, "BEACON")
            rate, period = self._beacon_clock(at)
            for n in (period, period + 1):
                center = self.beacon_start + n * BEACON_PERIOD / rate
                state = self._window(at, center, self.radio_plan.beacon, "BEACON")
                if state:
                    return state
            if self.ping_acknowledged:
                time = self.beacon_time + period * BEACON_PERIOD
                origin = self.beacon_start + period * BEACON_PERIOD
                for slot in ping_slots(time, self.session.address, self.periodicity, origin):
                    center = self.beacon_start + (slot - self.beacon_start) / rate
                    state = self._window(at, center, self.radio_plan.ping, "PING")
                    if state:
                        return state
        return RadioState("SLEEP")

    def receive_slot(self, profile: RadioProfile, start: float) -> str | None:
        if self.radio.occupied(start):
            return None
        state = self.radio_state(start)
        return state.slot if state.mode == "RX" and state.profile == profile else None

    def begin_receive(self, profile: RadioProfile, start: float, end: float) -> RadioOperation | None:
        """Latch a preamble using the selected tuning and reserve one receiver.

        Class A receive windows take priority over ongoing Class B/C reception
        (TS001-1.0.4, section 3.3.5). A frame already latched in RX1 may finish
        across RX2; it is not subject to this lower-priority cutoff.
        """
        slot = self.receive_slot(profile, start)
        if slot is None:
            return None
        interrupted = False
        if slot not in ("RX1", "RX2"):
            for center, _, _ in self._class_a_windows():
                cutoff = center - self.window_tolerance - self.radio.settling_time
                if start < cutoff < end:
                    end = cutoff
                    interrupted = True
                    break
        try:
            return self.radio.reserve(start, end, RadioState("RX", profile, slot), interrupted=interrupted)
        except ValueError:
            return None

    def receive(self, payload: bytes, profile: RadioProfile, start: float) -> str | None:
        """Complete an isolated reception; event-driven simulations use both phases."""
        operation = self.begin_receive(profile, start, start + profile.airtime(len(payload)))
        if operation is None:
            return None
        return self.finish_receive(payload, operation)

    def finish_receive(self, payload: bytes, operation: RadioOperation) -> str:
        """Validate a demodulated frame and commit its state exactly once.

        The caller invokes this after demodulation, at the operation's end in
        the virtual clock. Invalid candidates leave session/counter state
        unchanged, while their reserved airtime remains occupied.
        """
        if not any(operation is item for item in self.radio.operations) or operation.state.mode != "RX":
            raise ValueError("Unknown reception")
        if operation.interrupted:
            raise ValueError("Reception interrupted by a Class A receive window")
        if id(operation) in self._finished_receptions:
            raise ValueError("Reception already delivered")
        slot, start = operation.state.slot, operation.start
        if slot == "BEACON":
            time = decode_beacon(payload, require_gateway_crc=False)
            if self.beacon_time is not None and time <= self.beacon_time:
                raise ValueError("Stale beacon")
            self.beacon_time, self.beacon_start = time, start
        elif self.joining:
            answer = mac.read_join_accept_settings(self.app_key, payload, self.dev_nonce)
            if answer.nonce <= self.app_nonce:
                raise ValueError("Replayed JoinAccept")
            self.session, self.app_nonce = answer.session, answer.nonce
            self.receive_delay = answer.receive_delay
            self.up_counter, self.down_counter = 0, -1
            self.joining = False
            self.windows_closed = True
        else:
            data = mac.read_data(self.session, payload, self.down_counter, downlink=True)
            if data.options not in (b"", b"\x10"):
                raise ValueError("Unsupported MAC command")
            self.down_counter = data.counter
            if data.options == b"\x10" and self.device_class == "B" and self.ping_request_pending:
                self.ping_acknowledged = True
                self.ping_request_pending = False
            self.received.append({"slot": slot, "payload": data.payload.hex(), "counter": data.counter})
            if slot in ("RX1", "RX2"):
                self.windows_closed = True
        self._finished_receptions.add(id(operation))
        return slot
