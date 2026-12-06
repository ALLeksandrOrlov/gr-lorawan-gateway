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


def test_single_radio_latches_foreign_frame_and_rejects_tx_until_settled():
    d = device("C")
    foreign = Session(0x02000002, bytes([1]) * 16, bytes([2]) * 16)
    packet = data_frame(foreign, 0, b"not-for-this-node", downlink=True)
    end = 1 + RX2.airtime(len(packet))
    with pytest.raises(ValueError):
        d.receive(packet, RX2, 1)
    assert d.radio_state(1.1).mode == "RX"
    assert d.receive_slot(RX2, 1.1) is None
    with pytest.raises(ValueError, match="busy"):
        d.uplink(b"blocked", 1.1)
    assert d.radio_state(end + d.radio.settling_time / 2).mode == "TUNING"
    assert d.radio_state(end + 2 * d.radio.settling_time).slot == "RXC"
    assert d.uplink(b"free", end + 2 * d.radio.settling_time)


def test_class_b_cannot_listen_for_beacon_during_rx1_or_between_tracking_windows():
    d = device("B")
    assert d.radio_state(0).profile == BEACON
    tx = d.uplink(b"first", 1)
    at = tx.end_time + 1
    assert d.receive_slot(BEACON, at) is None
    assert d.radio_state(at).profile == rx1(tx.profile)
    assert d.receive(encode_beacon(128), BEACON, 128.0015) == "BEACON"
    assert d.receive_slot(BEACON, 200) is None
    assert d.radio_state(200).mode == "SLEEP"
    assert d.receive_slot(BEACON, 256.0015) == "BEACON"
    with pytest.raises(ValueError, match="beacon reservation"):
        d.uplink(b"too-close-to-beacon", 255)


def test_radio_tunes_before_windows_and_holds_long_reception_across_rx2():
    d = device("C")
    tx = d.uplink(b"request", 1)
    center = tx.end_time + 1
    assert d.radio_state(center - d.window_tolerance - 0.0005).mode == "TUNING"
    assert d.receive_slot(RX2, center) is None
    # Receiving a long RX1 frame must keep the same tuning beyond the next window.
    op = d.begin_receive(rx1(tx.profile), center, center + 1.5)
    assert op is not None
    assert d.radio_state(center + 1).profile == rx1(tx.profile)
    assert d.receive_slot(RX2, center + 1) is None


def test_clock_drift_moves_class_b_ping_windows_and_loss_returns_to_beacon_search():
    d = device("B")
    d.ping_acknowledged = True
    d.clock_drift_ppm = 1000
    d.receive(encode_beacon(128), BEACON, 128.0015)
    network_slot = ping_slots(256, d.session.address, d.periodicity)[0]
    predicted = d.beacon_start + (network_slot - d.beacon_start) / 1.001
    assert d.receive_slot(PING, network_slot) is None
    assert d.receive_slot(PING, predicted) == "PING"
    assert d.radio_state(d.beacon_start + BEACONLESS_LIMIT).profile == BEACON


def test_class_a_blocks_new_uplink_until_receive_windows_finish():
    d = device("A")
    tx = d.uplink(b"one", 1)
    with pytest.raises(ValueError, match="windows"):
        d.uplink(b"two", tx.end_time + 0.5)
    assert d.up_counter == 1
    d.uplink(b"two", tx.end_time + 2.1)
    assert d.up_counter == 2


def test_gateway_turnaround_blanks_rx_and_reserves_tx_gap():
    radio = FakeRadio()
    radio.capabilities = RadioCapabilities(transmit=True, timed_transmit=True, rx_to_tx=0.01, tx_to_rx=0.02)
    gateway = Gateway(radio, lambda _: None)
    tx = Transmission(bytes(17), RX2, 2)
    gateway.schedule(tx)
    assert not gateway.receive(ReceivedPacket(bytes(17), RadioProfile(), 1.995))
    duration = RadioProfile().airtime(17)
    assert not gateway.receive(ReceivedPacket(bytes(17), RadioProfile(), tx.end_time + 0.01 + duration))
    assert gateway.receive(ReceivedPacket(bytes(17), RadioProfile(), tx.end_time + 0.03 + duration))
    with pytest.raises(ScheduleError, match="COLLISION"):
        gateway.schedule(replace(tx, start_time=tx.end_time + 0.025))
    gateway.schedule(replace(tx, start_time=tx.end_time + 0.031))
