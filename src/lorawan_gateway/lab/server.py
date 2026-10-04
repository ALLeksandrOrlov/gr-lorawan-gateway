"""Small deterministic network-server fixture, not a replacement for ChirpStack.

Keeps gateway tests independent of databases, MQTT and wall-clock services.
Uses real LoRaWAN wire frames. Only PingSlotInfo MAC command is supported.
"""

import struct
from dataclasses import dataclass

from .. import lorawan as mac
from ..beacon import BEACON_DELAY, encode_beacon, ping_slots
from ..gateway import ScheduleError
from ..radio import BEACON, PING, RX2, Transmission, rx1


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


class NetworkServer:
    def __init__(self):
        self.devices = {}
        self.gateway = None
        self.app_nonce = 0
        self.net_id = 0
        self.events = []
        self.processing_delay = 0.05

    def register(self, device):
        self.devices[device.dev_eui] = Registration(
            device.app_eui, device.app_key, device.device_class, 0x02000000 + len(self.devices) + 1
        )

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
            answer = mac.join_accept(registration.app_key, self.app_nonce, self.net_id, registration.address)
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
        self.events.append(
            {"kind": "uplink", "address": address, "payload": frame.payload.hex(), "counter": frame.counter}
        )
        answer = self.make_downlink(
            registration, b"echo:" + frame.payload if frame.port else b"", options=options, port=frame.port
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
        now = uplink.end_time + self.processing_delay
        delay = 5 if join else 1
        for offset, profile, slot in [(delay, rx1(uplink.profile), "RX1"), (delay + 1, RX2, "RX2")]:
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
        self.gateway.schedule(Transmission(encode_beacon(gps_time), BEACON, gps_time + BEACON_DELAY))

    def class_b_downlink(self, dev_eui, payload, gps_time, slot_index=0):
        device = self.devices[dev_eui]
        if device.device_class != "B" or device.periodicity is None:
            raise ValueError("Class B ping slots not negotiated")
        time = ping_slots(gps_time, device.address, device.periodicity)[slot_index]
        self.gateway.schedule(Transmission(self.make_downlink(device, payload), PING, time))

    def class_c_downlink(self, dev_eui, payload, time):
        device = self.devices[dev_eui]
        if device.device_class != "C":
            raise ValueError("Not a Class C device")
        self.gateway.schedule(Transmission(self.make_downlink(device, payload), RX2, time))
