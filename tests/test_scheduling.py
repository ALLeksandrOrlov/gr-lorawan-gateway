from dataclasses import replace

import pytest

from lorawan_gateway.backends.base import RadioCapabilities
from lorawan_gateway.beacon import BEACONLESS_LIMIT, encode_beacon, ping_slots
from lorawan_gateway.gateway import Gateway, ScheduleError
from lorawan_gateway.lab.devices import Device
from lorawan_gateway.lab.server import NetworkServer
from lorawan_gateway.lorawan import Session, data_frame
from lorawan_gateway.radio import BEACON, PING, RX2, RadioProfile, ReceivedPacket, Transmission, rx1


class FakeRadio:
    capabilities = RadioCapabilities(transmit=True, timed_transmit=True)

    def __init__(self):
        self.sent = []
        self.time = 0

    def now(self):
        return self.time

    def transmit(self, tx):
        self.sent.append(tx)


def device(cls):
    d = Device("test", cls, 1, 1, bytes(16))
    d.session = Session(0x02000001, bytes(16), bytes(16))
    return d


def test_gateway_rejects_late_overlapping_tx_and_drops_rx_during_tx():
    radio = FakeRadio()
    received = []
    gateway = Gateway(radio, received.append)
    tx = Transmission(bytes(17), RX2, 2)
    gateway.schedule(tx)
    with pytest.raises(ScheduleError, match="COLLISION"):
        gateway.schedule(replace(tx, start_time=2.1))
    with pytest.raises(ScheduleError, match="TOO_LATE"):
        gateway.schedule(replace(tx, start_time=0))
    assert not gateway.receive(ReceivedPacket(bytes(17), RadioProfile(), 2.1))
    assert gateway.receive(ReceivedPacket(bytes(17), RadioProfile(), 1))
    assert gateway.dropped_during_tx == 1 and len(received) == 1


def test_gateway_does_not_own_keys_or_parse_payloads():
    received = []
    gateway = Gateway(FakeRadio(), received.append)
    packet = ReceivedPacket(b"opaque radio bytes", RadioProfile(), 1)
    gateway.receive(packet)
    assert received == [packet]


def test_class_a_receive_windows_and_rx2_cancel():
    d = device("A")
    tx = d.uplink(b"hello", 0)
    t = tx.end_time
    assert d.receive_slot(rx1(tx.profile), t + 1) == "RX1"
    assert d.receive_slot(RX2, t + 2) == "RX2"
    assert d.receive_slot(RX2, t + 3) is None
    packet = data_frame(d.session, 0, b"answer", downlink=True)
    assert d.receive(packet, rx1(tx.profile), t + 1) == "RX1"
    assert d.receive_slot(RX2, t + 2) is None


def test_class_c_receive_and_rx1_priority():
    d = device("C")
    assert d.receive_slot(RX2, 0) == "RXC"
    tx = d.uplink(b"hello", 1)
    assert d.receive_slot(RX2, 1.01) is None
    assert d.receive_slot(RX2, tx.end_time + 0.5) == "RXC"
    assert d.receive_slot(RX2, tx.end_time + 1) is None
    assert d.receive_slot(rx1(tx.profile), tx.end_time + 1) == "RX1"
    assert d.receive_slot(RX2, tx.end_time + 3) == "RXC"


def test_class_b_beacon_acquisition_ping_and_loss():
    d = device("B")
    d.ping_acknowledged = True
    slots = ping_slots(128, d.session.address, d.periodicity)
    assert d.receive_slot(PING, slots[0]) is None
    assert d.receive(encode_beacon(128), BEACON, 128.0015) == "BEACON"
    assert d.receive_slot(PING, slots[0]) == "PING"
    assert d.receive_slot(PING, slots[0] + 0.1) is None
    later = ping_slots(256, d.session.address, d.periodicity)[0]
    assert d.receive_slot(PING, later) == "PING"  # ideal-clock beaconless operation
    assert d.receive_slot(PING, slots[0] + BEACONLESS_LIMIT) is None


def test_server_late_rx1_falls_back_to_rx2():
    radio = FakeRadio()
    server = NetworkServer()
    server.gateway = Gateway(radio, server.receive)
    server.processing_delay = 1.1
    server.reply(ReceivedPacket(bytes(17), RadioProfile(), 10), bytes(17))
    assert radio.sent[0].start_time == 12
    assert radio.sent[0].profile == RX2
    server.processing_delay = 3
    with pytest.raises(ScheduleError):
        server.reply(ReceivedPacket(bytes(17), RadioProfile(), 20), bytes(17))


def test_devnonce_replay_rejected_by_server():
    radio = FakeRadio()
    server = NetworkServer()
    server.gateway = Gateway(radio, server.receive)
    d = Device("test", "A", 1, 1, bytes(16))
    server.register(d)
    tx = d.join(1)
    packet = ReceivedPacket(tx.payload, tx.profile, tx.end_time)
    server.receive(packet)
    with pytest.raises(ValueError, match="DevNonce"):
        server.receive(packet)
