"""Finite-IQ LoRaWAN experiments driven by a virtual event clock.

The gateway DSP receives summed IQ without transmitter hints. A laboratory-only
association of decoded bytes to submitted bursts supplies virtual RF timestamps.
The event queue then applies radio availability and delivers MAC frames in time
order. This is not a measured sample-clock timestamp or a real-time benchmark.
"""

import argparse
import heapq
import itertools
from dataclasses import dataclass

from ..backends.simulation import SimulationRadio
from ..beacon import BEACON_RESERVED, ping_slots
from ..config import LabConfig
from ..gateway import Gateway, ScheduleError
from ..phy import GNUradioPHY
from ..radio import EU433, EU433_CHANNELS, RadioPlan, RadioProfile, ReceivedPacket, Transmission
from .devices import Device
from .frontend import RadioOperation
from .medium import RadioMedium
from .server import NetworkServer


@dataclass(frozen=True)
class UplinkCompletion:
    """An on-air uplink reaching its declared end in the laboratory clock."""

    device: Device
    transmission: Transmission
    decoded: bool


@dataclass(frozen=True)
class DownlinkCompletion:
    """One gateway transmission and the receivers that latched its preamble."""

    transmission: Transmission
    listeners: list[tuple[Device, RadioOperation]]
    unavailable: list[dict]


class Simulation:
    """Connect a gateway, a local server and single-radio devices through IQ."""

    def __init__(
        self,
        devices,
        *,
        noise_voltage=0.0,
        frequency_offset_hz=0.0,
        seed=1,
        frequencies=None,
        spreading_factors=range(7, 13),
        radio_plan=EU433,
        receive_delay=1,
    ):
        if not isinstance(radio_plan, RadioPlan):
            raise ValueError("radio_plan must be a RadioPlan")
        self.radio_plan = radio_plan
        channel = LabConfig(noise_voltage, frequency_offset_hz, seed)
        self.channel = dict(
            noise_voltage=channel.noise_voltage,
            frequency_offset_hz=channel.frequency_offset_hz,
            seed=channel.seed,
        )
        self.devices = list(devices)
        if len({d.name for d in self.devices}) != len(self.devices):
            raise ValueError("Device names must be unique in event reports")
        self.phy = GNUradioPHY()
        self.medium = RadioMedium(self.phy, center_frequency=radio_plan.center_frequency, **self.channel)
        self.server = NetworkServer(radio_plan=radio_plan, receive_delay=receive_delay)
        self.radio = SimulationRadio()
        self.gateway = Gateway(self.radio, self.server.receive)
        self.server.gateway = self.gateway
        self.events = []
        self.receiver_plan = dict(
            frequencies=tuple(radio_plan.uplink_channels if frequencies is None else frequencies),
            spreading_factors=tuple(spreading_factors),
            center_frequency=radio_plan.center_frequency,
        )
        for device in self.devices:
            self.server.register(device)

    def now(self):
        """Current virtual time in seconds, shared with the gateway backend."""
        return self.radio.now()

    def advance(self, time):
        self.radio.advance(time)

    def uplink(self, device, tx):
        """Run one complete exchange, including queued gateway downlinks."""
        self.uplinks([(device, tx)])

    def _prepare_uplinks(self, transmissions, amplitudes, offsets):
        """Validate the whole batch before publishing any waveform."""
        count = len(transmissions)
        if len(amplitudes) != count or len(offsets) != count:
            raise ValueError("One amplitude/CFO is required per transmission")
        identities = {(tx.payload, tx.profile) for _, tx in transmissions}
        if len(identities) != count:
            raise ValueError("Duplicate packet/profile has ambiguous virtual RF time")
        if len({id(device) for device, _ in transmissions}) != count:
            raise ValueError("Submit at most one uplink per device per batch")
        for (device, tx), amplitude, offset in zip(transmissions, amplitudes, offsets, strict=True):
            if not any(d is device for d in self.devices) or tx.profile.downlink or tx != device.last_tx:
                raise ValueError("Expected a registered device's current uplink")
            if tx.start_time < self.now():
                raise ValueError("Uplink is in the past")
            self.medium.validate_transmission(tx, amplitude=amplitude, frequency_offset_hz=offset)
        # Staging prevents a failed encoding from leaving a ghost transmitter.
        return [
            self.medium.prepare(tx, amplitude=amplitude, frequency_offset_hz=offset)
            for (_, tx), amplitude, offset in zip(transmissions, amplitudes, offsets, strict=True)
        ]

    def _decode_uplink_groups(self, groups):
        """Associate decoded identities only within the RF interval they occupy."""
        decoded = set()
        for start, end, group in groups:
            packets = self.phy.decode_gateway(self.medium.render(start, end), **self.receiver_plan)
            identities = {(burst.tx.payload, burst.tx.profile) for burst in group}
            decoded.update(identities.intersection(packets))
            self.events.append(
                {
                    "kind": "shared_uplink_iq",
                    "at": start,
                    "until": end,
                    "transmissions": len(group),
                    "decoded": len(packets),
                }
            )
        return decoded

    def uplinks(self, transmissions, *, amplitudes=None, frequency_offsets=None):
        """Run one possibly overlapping uplink per device and its downlinks.

        Decoding uses complete finite RF groups. Byte/profile identities supply
        virtual timing only after DSP has recovered a packet; duplicate identities
        in one batch are therefore rejected. Half-duplex gateway blanking is a
        separate event-time decision and can reject a PHY-decodable packet.
        """
        transmissions = list(transmissions)
        count = len(transmissions)
        amplitudes = [1.0] * count if amplitudes is None else list(amplitudes)
        offsets = [0.0] * count if frequency_offsets is None else list(frequency_offsets)
        bursts = self._prepare_uplinks(transmissions, amplitudes, offsets)
        groups = self.medium.groups(bursts)
        original_size = len(self.medium.bursts)
        self.medium.bursts.extend(bursts)
        try:
            decoded = self._decode_uplink_groups(groups)
        except Exception:
            del self.medium.bursts[original_size:]
            raise
        sequence = itertools.count()
        pending = [
            (tx.end_time, next(sequence), UplinkCompletion(device, tx, (tx.payload, tx.profile) in decoded))
            for device, tx in transmissions
        ]
        heapq.heapify(pending)
        self._run(pending, sequence)

    def drain(self):
        """Execute already scheduled beacons, ping slots and Class C downlinks."""
        self._run([], itertools.count())

    def _complete_uplink(self, completion):
        device, tx = completion.device, completion.transmission
        event = {
            "kind": "uplink_iq",
            "device": device.name,
            "at": tx.start_time,
            "end": tx.end_time,
            "samples": round(tx.profile.airtime(len(tx.payload)) * tx.profile.sample_rate),
            "decoded": int(completion.decoded),
            "sf": tx.profile.sf,
            "frequency": tx.profile.frequency,
            "gateway_received": False,
            "server_accepted": False,
            "outcome": "phy_lost",
        }
        self.events.append(event)
        if not completion.decoded:
            return
        before_gateway = self.gateway.received
        before_server = len(self.server.events)
        error = None
        try:
            self.gateway.receive(ReceivedPacket(tx.payload, tx.profile, tx.end_time))
        except (ValueError, ScheduleError) as exc:
            error = exc
        forwarded = self.gateway.received > before_gateway
        accepted = any(e["kind"] in ("join", "uplink") for e in self.server.events[before_server:])
        event.update(gateway_received=forwarded, server_accepted=accepted)
        if not forwarded:
            event["outcome"] = "gateway_tx_blocked"
        elif error is None:
            event["outcome"] = "accepted" if accepted else "forwarded"
        else:
            # Acceptance comes from the server ledger, not the exception type:
            # an unschedulable response does not undo an authenticated uplink.
            event["outcome"] = "accepted_no_reply" if accepted else "server_rejected"
            self.events.append(
                {
                    "kind": "server_rejected",
                    "device": device.name,
                    "at": tx.end_time,
                    "reason": str(error),
                    "stage": "downlink_schedule" if accepted else "uplink_validation",
                }
            )

    def _receive_downlink(self, device, operation, tx):
        attempt = {"device": device.name, "slot": operation.state.slot, "decoded": 0, "outcome": "phy_lost"}
        if operation.interrupted:
            attempt.update(outcome="preempted", end=operation.end)
            return attempt, None
        profile = operation.state.profile
        iq = self.medium.device_iq(operation.start, operation.end, profile)
        packets = self.phy.decode(iq, profile)
        attempt["decoded"] = len(packets)
        # Without sample-clock packet timestamps, another frame found in this
        # interval cannot be assigned to the current radio operation safely.
        if tx.payload not in packets:
            return attempt, None
        try:
            slot = device.finish_receive(tx.payload, operation)
        except ValueError as exc:
            attempt.update(outcome="mac_rejected", reason=str(exc))
            return attempt, None
        attempt["outcome"] = "accepted"
        return attempt, {"device": device.name, "slot": slot}

    def _complete_downlink(self, completion):
        tx = completion.transmission
        attempts, accepted = [], []
        for device, operation in completion.listeners:
            attempt, delivery = self._receive_downlink(device, operation, tx)
            attempts.append(attempt)
            if delivery is not None:
                accepted.append(delivery)
        self.events.append(
            {
                "kind": "downlink_iq",
                "at": tx.start_time,
                "end": tx.end_time,
                "samples": round(tx.profile.airtime(len(tx.payload)) * tx.profile.sample_rate),
                "accepted": accepted,
                "listeners": len(completion.listeners),
                "beacon": tx.profile.beacon,
                "sf": tx.profile.sf,
                "frequency": tx.profile.frequency,
                "attempts": attempts,
                "unavailable": completion.unavailable,
            }
        )

    def _start_downlink(self, tx):
        self.medium.add(tx)
        listeners, unavailable = [], []
        for device in self.devices:
            operation = device.begin_receive(tx.profile, tx.start_time, tx.end_time)
            if operation is not None:
                listeners.append((device, operation))
            else:
                state = device.radio_state(tx.start_time)
                unavailable.append({"device": device.name, "mode": state.mode, "slot": state.slot})
        return DownlinkCompletion(tx, listeners, unavailable)

    def _run(self, pending, sequence):
        """Apply RF completions before new TX starts at equal virtual times."""
        while pending or self.radio.queue:
            next_tx = self.radio.queue[0][0] if self.radio.queue else float("inf")
            if pending and pending[0][0] <= next_tx:
                at, _, completion = heapq.heappop(pending)
                self.advance(at)
                if isinstance(completion, UplinkCompletion):
                    self._complete_uplink(completion)
                else:
                    self._complete_downlink(completion)
            else:
                tx = self.radio.pop()
                self.advance(tx.start_time)
                completion = self._start_downlink(tx)
                heapq.heappush(pending, (tx.end_time, next(sequence), completion))
        self.medium.discard_before(self.now())

    def announce_class_b(self, device):
        """Send the authenticated ClassB bit after acquisition and reservation.

        Server readiness must come from an uplink, never from direct access to
        device state. Empty application data avoids a synthetic sensor message.
        """
        if device.beacon_start is None:
            raise ValueError("Class B device has not acquired a beacon")
        at = max(self.now() + 3, device.beacon_start + BEACON_RESERVED + 0.01)
        self.uplink(device, device.uplink(b"", at, port=None))
        if not self.server.devices[device.dev_eui].class_b_enabled:
            raise RuntimeError("Server did not receive Class B synchronization announcement")

    def schedule_ping(self, device, payload):
        """Select an available negotiated ping slot in the last beacon period."""
        if device.beacon_time is None:
            raise ValueError("Class B device has not acquired a beacon")
        slots = ping_slots(device.beacon_time, device.session.address, device.periodicity)
        for index, at in enumerate(slots):
            if at < self.now() + self.gateway.min_lead_time:
                continue
            try:
                self.server.class_b_downlink(device.dev_eui, payload, device.beacon_time, index)
            except ScheduleError:
                continue
            return
        raise ScheduleError("No available Class B ping slot in the current beacon period")


def run_demo(*, noise_voltage=0.0, frequency_offset_hz=0.0, seed=1):
    # Public deterministic credentials, for simulation only.
    devices = [
        Device(
            f"node-{cls.lower()}",
            cls,
            i + 1,
            0x0102030405060708,
            bytes([i + 1]) * 16,
            profile=RadioProfile(frequency=EU433_CHANNELS[i]),
        )
        for i, cls in enumerate("ABC")
    ]
    sim = Simulation(devices, noise_voltage=noise_voltage, frequency_offset_hz=frequency_offset_hz, seed=seed)
    for device in devices:
        sim.uplink(device, device.join(sim.now() + 1))
        sim.drain()
        if device.session is None:
            raise RuntimeError(f"{device.name}: OTAA failed")
    a, b, c = devices
    for device in devices:
        sim.uplink(device, device.uplink(f"hello-{device.device_class}".encode(), sim.now() + 1))
        sim.drain()
    # Exercise RX2 fallback when the server misses RX1's scheduling deadline.
    sim.server.processing_delay = 1.2
    sim.uplink(a, a.uplink(b"rx2", sim.now() + 1))
    sim.drain()
    sim.server.processing_delay = 0.05
    sim.uplink(b, b.request_ping_slots(sim.now() + 1))
    sim.drain()
    beacon_time = (int(sim.now()) // 128 + 1) * 128
    sim.server.beacon(beacon_time)
    sim.drain()
    if b.beacon_time is None:
        raise RuntimeError("Class B beacon was not acquired")
    sim.announce_class_b(b)
    sim.schedule_ping(b, b"ping-B")
    sim.drain()
    sim.server.class_c_downlink(c.dev_eui, b"async-C", sim.now() + 1)
    sim.drain()
    expected = [(d, f"echo:hello-{d.device_class}".encode(), "RX1") for d in devices]
    expected += [(a, b"echo:rx2", "RX2"), (b, b"ping-B", "PING"), (c, b"async-C", "RXC")]
    for device, payload, slot in expected:
        if not any(item["payload"] == payload.hex() and item["slot"] == slot for item in device.received):
            raise RuntimeError(f"{device.name}: missing {slot} payload {payload!r}")
    return {
        "status": "passed",
        "engine": "GNU Radio + gr-lora_sdr",
        "clock": "virtual GPS seconds; not a real-time timing benchmark",
        "channel": sim.channel,
        "simulated_seconds": sim.now(),
        "devices": [
            {
                "name": d.name,
                "class": d.device_class,
                "joined": d.session is not None,
                "beacon_time": d.beacon_time,
                "received": d.received,
            }
            for d in devices
        ],
        "gateway_uplinks": sim.gateway.received,
        "events": sim.events,
    }


def run_concurrent_demo(**channel):
    """Three simultaneous uplinks, one gateway transmitter, two available windows."""
    devices = [
        Device(f"parallel-{i}", "A", i + 1, 1, bytes([i + 1]) * 16, profile=RadioProfile(frequency=frequency))
        for i, frequency in enumerate(EU433_CHANNELS)
    ]
    sim = Simulation(devices, **channel)
    for device in devices:
        sim.uplink(device, device.join(sim.now() + 1))
        if device.session is None:
            raise RuntimeError("Concurrent scenario: OTAA failed")
    before = sim.gateway.received
    at = sim.now() + 1
    sim.uplinks([(device, device.uplink(b"parallel", at)) for device in devices])
    delivered = sum(len(d.received) for d in devices)
    rejected = [e for e in sim.events if e["kind"] == "server_rejected"]
    if sim.gateway.received - before != 3 or delivered != 2 or len(rejected) != 1:
        raise RuntimeError("Expected three uplinks, two downlinks and one TX-capacity rejection")
    return {
        "status": "passed",
        "scenario": "concurrent",
        "engine": "GNU Radio + gr-lora_sdr",
        "clock": "virtual RF time",
        "gateway_uplinks": sim.gateway.received,
        "concurrent_uplinks": sim.gateway.received - before,
        "downlinks_delivered": delivered,
        "downlinks_rejected": len(rejected),
        "events": sim.events,
    }


def main(argv=None):
    from ..cli import simulate, simulation_arguments

    parser = argparse.ArgumentParser(description=__doc__)
    simulation_arguments(parser)
    simulate(parser.parse_args(argv))


if __name__ == "__main__":
    main()
