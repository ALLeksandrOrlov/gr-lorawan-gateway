"""Hardware-free IQ simulation with logical time and a real GNU Radio PHY."""

import argparse

from ..backends.simulation import SimulationRadio
from ..gateway import Gateway
from ..phy import GNUradioPHY
from ..radio import EU433_CHANNELS, RadioProfile, ReceivedPacket
from .devices import Device
from .server import NetworkServer


class Simulation:
    def __init__(self, devices, *, noise_voltage=0.0, frequency_offset_hz=0.0, seed=1):
        self.devices = devices
        self.phy = GNUradioPHY()
        self.server = NetworkServer()
        self.radio = SimulationRadio()
        self.gateway = Gateway(self.radio, self.server.receive)
        self.server.gateway = self.gateway
        self.events = []
        self.channel = dict(noise_voltage=noise_voltage, frequency_offset_hz=frequency_offset_hz, seed=seed)
        for device in devices:
            self.server.register(device)

    def now(self):
        return self.radio.now()

    def advance(self, time):
        self.radio.advance(time)

    def uplink(self, device, tx):
        if self.radio.queue:
            raise ValueError("Drain scheduled downlinks before next uplink")
        self.advance(tx.start_time)
        iq = self.phy.encode(tx.payload, tx.profile)
        wideband = self.phy.wideband(iq, tx.profile.frequency)
        received = self.phy.decode_gateway(wideband, **self.channel)
        self.advance(tx.end_time)
        self.events.append(
            {
                "kind": "uplink_iq",
                "device": device.name,
                "at": tx.start_time,
                "samples": len(iq),
                "decoded": len(received),
                "sf": tx.profile.sf,
                "frequency": tx.profile.frequency,
            }
        )
        for payload, received_profile in received:
            self.gateway.receive(ReceivedPacket(payload, received_profile, tx.end_time))

    def drain(self):
        while self.radio.queue:
            tx = self.radio.pop()
            self.advance(tx.start_time)
            iq = self.phy.encode(tx.payload, tx.profile)
            # RF broadcast: every eligible receiver gets decoded bytes and verifies its address/MIC.
            listeners = [d for d in self.devices if d.receive_slot(tx.profile, tx.start_time)]
            packets = self.phy.decode(iq, tx.profile, **self.channel) if listeners else []
            accepted = []
            for device in listeners:
                for packet in packets:
                    try:
                        slot = device.receive(packet, tx.profile, tx.start_time)
                    except ValueError:
                        continue
                    if slot:
                        accepted.append({"device": device.name, "slot": slot})
            self.events.append(
                {
                    "kind": "downlink_iq",
                    "at": tx.start_time,
                    "samples": len(iq),
                    "accepted": accepted,
                    "beacon": tx.profile.beacon,
                    "sf": tx.profile.sf,
                    "frequency": tx.profile.frequency,
                }
            )
            self.advance(tx.end_time)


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
    sim.server.class_b_downlink(b.dev_eui, b"ping-B", beacon_time)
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


def main(argv=None):
    from ..cli import simulate, simulation_arguments

    parser = argparse.ArgumentParser(description=__doc__)
    simulation_arguments(parser)
    simulate(parser.parse_args(argv))


if __name__ == "__main__":
    main()
