"""Small deterministic network-server fixture, not a replacement for ChirpStack.

Keeps gateway tests independent of databases, MQTT and wall-clock services.
Uses real LoRaWAN wire frames. Only PingSlotInfo MAC command is supported.
"""

import struct
from dataclasses import dataclass

from .. import lorawan as mac
from ..beacon import BEACON_DELAY, encode_beacon, ping_slots
from ..gateway import ScheduleError
from ..radio import EU433, RadioPlan, Transmission


@dataclass
class Registration:
    app_eui: int
    app_key: bytes
    device_class: str
    address: int
    session: mac.Session | None = None
    last_dev_nonce: int = -1
    up_counter: int = -1
    down_counter: int = 0
    periodicity: int | None = None
    class_b_enabled: bool = False


class NetworkServer:
    """Authenticate uplinks and schedule fixture responses through one gateway.

    Registrations represent provisioned identities, while sessions and counters
    are established by OTAA. This finite fixture keeps that state in memory;
    a hardware-facing server must persist nonce and frame-counter history.
    """

    def __init__(self, *, radio_plan=EU433, receive_delay=1):
        if not isinstance(radio_plan, RadioPlan):
            raise ValueError("radio_plan must be a RadioPlan")
        self.radio_plan = radio_plan
        self.receive_delay = mac.validate_receive_delay(receive_delay)
        self.devices = {}
        self.gateway = None
        self.app_nonce = 0
        self.net_id = 0
        self.events = []
        self.processing_delay = 0.05
        # Unconfirmed application uplinks need not receive an echo. Experiments
        # can isolate gateway RX capacity without its own TX blanking reception.
        self.echo_uplinks = True

    def register(self, device):
        """Provision a simulated device that uses this server's regional defaults."""
        if device.radio_plan != self.radio_plan:
            raise ValueError("Device and server radio plans differ")
        return self.register_credentials(
            dev_eui=device.dev_eui,
            app_eui=device.app_eui,
            app_key=device.app_key,
            device_class=device.device_class,
        )

    def register_credentials(self, *, dev_eui, app_eui, app_key, device_class="A", address=None):
        """Provision a real or virtual endpoint without constructing a Device.

        EUIs are unsigned 64-bit integers; AppKey is 16 immutable bytes. The
        endpoint must select the same regional plan because JoinAccept without
        CFList does not communicate default frequencies.
        """
        for name, value in (("DevEUI", dev_eui), ("AppEUI", app_eui)):
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 1 << 64:
                raise ValueError(f"{name} must be an unsigned 64-bit integer")
        if not isinstance(app_key, bytes) or len(app_key) != 16:
            raise ValueError("AppKey must contain 16 immutable bytes")
        if device_class not in ("A", "B", "C"):
            raise ValueError("Device class must be A, B, or C")
        if dev_eui in self.devices:
            raise ValueError("DevEUI is already registered")
        assigned = {registration.address for registration in self.devices.values()}
        if address is None:
            address = 0x02000001
            while address in assigned:
                address += 1
        if isinstance(address, bool) or not isinstance(address, int) or not 0 < address < 1 << 32:
            raise ValueError("DevAddr must be a nonzero unsigned 32-bit integer")
        if address in assigned:
            raise ValueError("DevAddr is already registered")
        registration = Registration(app_eui, app_key, device_class, address)
        self.devices[dev_eui] = registration
        return registration

    def receive(self, packet):
        raw = packet.payload
        if not raw:
            raise ValueError("Empty packet")
        if raw[0] == 0:
            if len(raw) != 23:
                raise ValueError("Invalid join length")
            dev_eui = struct.unpack("<Q", raw[9:17])[0]
            registration = self.devices.get(dev_eui)
            if registration is None:
                raise ValueError("Unknown DevEUI")
            app_eui, _, nonce = mac.read_join_request(registration.app_key, raw)
            if app_eui != registration.app_eui or nonce <= registration.last_dev_nonce:
                raise ValueError("Wrong AppEUI or reused DevNonce")
            self.app_nonce += 1
            registration.last_dev_nonce = nonce
            registration.session = mac.derive_session(
                registration.app_key, self.app_nonce, self.net_id, nonce, registration.address
            )
            registration.up_counter, registration.down_counter = -1, 0
            registration.periodicity = None
            registration.class_b_enabled = False
            answer = mac.join_accept(
                registration.app_key,
                self.app_nonce,
                self.net_id,
                registration.address,
                receive_delay=self.receive_delay,
            )
            self.events.append({"kind": "join", "dev_eui": f"{dev_eui:016x}"})
            self.reply(packet, answer, join=True)
            return
        if len(raw) < 12:
            raise ValueError("Truncated data frame")
        address = int.from_bytes(raw[1:5], "little")
        registration = next((d for d in self.devices.values() if d.address == address and d.session), None)
        if registration is None:
            raise ValueError("Unknown DevAddr")
        frame = mac.read_data(registration.session, raw, registration.up_counter)
        options = b""
        if frame.options:
            if len(frame.options) != 2 or frame.options[0] != 0x10 or frame.options[1] > 7:
                raise ValueError("Unsupported MAC command")
            registration.periodicity = frame.options[1]
            options = b"\x10"
        registration.up_counter = frame.counter
        # Periodicity negotiation does not prove that a beacon was received.
        # Only an authenticated uplink carrying ClassB advertises readiness.
        registration.class_b_enabled = (
            registration.device_class == "B"
            and registration.periodicity is not None
            and frame.class_b
            and not frame.options
        )
        self.events.append(
            {"kind": "uplink", "address": address, "payload": frame.payload.hex(), "counter": frame.counter}
        )
        if self.echo_uplinks or options:
            answer = self.make_downlink(
                registration,
                b"echo:" + frame.payload if frame.port else b"",
                options=options,
                port=frame.port,
            )
            self.reply(packet, answer)

    def make_downlink(self, registration, payload, *, options=b"", port=1):
        if registration.session is None:
            raise ValueError("No session")
        result = mac.data_frame(
            registration.session,
            registration.down_counter,
            payload,
            downlink=True,
            options=options,
            port=port,
        )
        registration.down_counter += 1
        return result

    def reply(self, uplink, payload, join=False):
        """Try RX1, then RX2, using the uplink's end as the timing reference."""
        now = uplink.end_time + self.processing_delay
        delay = 5 if join else self.receive_delay
        windows = (
            (delay, self.radio_plan.rx1(uplink.profile), "RX1"),
            (delay + 1, self.radio_plan.rx2, "RX2"),
        )
        for offset, profile, slot in windows:
            tx = Transmission(payload, profile, uplink.end_time + offset)
            if tx.start_time < now + self.gateway.min_lead_time:
                continue
            try:
                self.gateway.schedule(tx)
                self.events.append({"kind": "scheduled", "slot": slot, "at": tx.start_time})
                return
            except ScheduleError:
                continue
        raise ScheduleError("No available Class A receive window")

    def beacon(self, gps_time):
        self.gateway.schedule(
            Transmission(encode_beacon(gps_time), self.radio_plan.beacon, gps_time + BEACON_DELAY)
        )

    def class_b_downlink(self, dev_eui, payload, gps_time, slot_index=0):
        """Schedule a ping only after the device has advertised Class B readiness."""
        device = self.devices[dev_eui]
        if device.device_class != "B" or device.periodicity is None:
            raise ValueError("Class B ping slots not negotiated")
        if not device.class_b_enabled:
            raise ValueError("Class B synchronization has not been announced by an uplink")
        time = ping_slots(gps_time, device.address, device.periodicity)[slot_index]
        self.gateway.schedule(Transmission(self.make_downlink(device, payload), self.radio_plan.ping, time))

    def class_c_downlink(self, dev_eui, payload, time):
        device = self.devices[dev_eui]
        if device.device_class != "C":
            raise ValueError("Not a Class C device")
        self.gateway.schedule(Transmission(self.make_downlink(device, payload), self.radio_plan.rx2, time))
