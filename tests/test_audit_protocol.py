"""Protocol regressions derived from TS001-1.0.4 and LoRaMac-node behavior.

These tests cross the MAC/radio boundary without depending on GNU Radio: they
exercise priorities and authenticated state transitions, not DSP throughput.
"""

from dataclasses import replace

import pytest

from lorawan_gateway import lorawan as mac
from lorawan_gateway.backends.base import RadioCapabilities
from lorawan_gateway.beacon import BEACON_GUARD, BEACON_RESERVED, BEACONLESS_LIMIT, encode_beacon, ping_slots
from lorawan_gateway.gateway import Gateway
from lorawan_gateway.lab.devices import Device
from lorawan_gateway.lab.server import NetworkServer
from lorawan_gateway.radio import BEACON, PING, RX2, RadioProfile, ReceivedPacket, Transmission, rx1


class RecordingRadio:
    capabilities = RadioCapabilities(transmit=True, timed_transmit=True)

    def __init__(self):
        self.sent = []

    def now(self):
        return 0.0

    def transmit(self, transmission):
        self.sent.append(transmission)


def activated(device_class):
    device = Device("node", device_class, 1, 1, bytes(16))
    device.session = mac.Session(0x02000001, bytes(16), bytes(16))
    return device


@pytest.mark.parametrize("window", [1, 2])
def test_class_c_reception_yields_to_each_class_a_window(window):
    """An RXC frame cannot suppress either mandatory post-uplink window."""
    device = activated("C")
    uplink = device.uplink(b"request", 1.0)
    center = uplink.end_time + window
    operation = device.begin_receive(RX2, center - 0.5, center + 0.5)
    assert operation is not None and operation.interrupted
    assert operation.end == pytest.approx(center - device.window_tolerance - device.radio.settling_time)
    expected_profile = rx1(uplink.profile) if window == 1 else RX2
    assert device.receive_slot(expected_profile, center) == f"RX{window}"
    answer = mac.data_frame(device.session, 0, b"answer", downlink=True)
    with pytest.raises(ValueError, match="interrupted"):
        device.finish_receive(answer, operation)
    assert device.down_counter == -1
    assert device.receive(answer, expected_profile, center) == f"RX{window}"


def test_class_b_ping_reception_yields_to_rx1():
    device = activated("B")
    device.ping_acknowledged = True
    device.receive(encode_beacon(128), BEACON, 128.0015)
    ping_start = ping_slots(128, device.session.address, device.periodicity)[0]
    uplink = device.uplink(b"request", ping_start - 0.7)
    operation = device.begin_receive(PING, ping_start, ping_start + 1.0)
    assert operation is not None and operation.interrupted
    assert device.receive_slot(rx1(uplink.profile), uplink.end_time + 1) == "RX1"


def test_class_b_readiness_is_announced_and_withdrawn_by_authenticated_uplinks():
    """Knowing a requested periodicity does not imply that the node has a clock."""
    device = activated("B")
    radio = RecordingRadio()
    server = NetworkServer()
    server.gateway = Gateway(radio, server.receive)
    server.echo_uplinks = False
    server.register(device)
    registration = server.devices[device.dev_eui]
    registration.session = device.session

    request = device.request_ping_slots(1.0)
    server.receive(ReceivedPacket(request.payload, request.profile, request.end_time))
    answer = radio.sent[-1]
    device.receive(answer.payload, answer.profile, answer.start_time)
    assert device.ping_acknowledged
    with pytest.raises(ValueError, match="synchronization"):
        server.class_b_downlink(device.dev_eui, b"too early", 128)

    device.receive(encode_beacon(128), BEACON, 128.0015)
    assert device.class_b_enabled(131)
    # The server still knows only the last received uplink, not simulator state.
    assert not registration.class_b_enabled
    announcement = device.uplink(b"ready", 128.0015 + BEACON_RESERVED + 0.01)
    server.receive(ReceivedPacket(announcement.payload, announcement.profile, announcement.end_time))
    assert registration.class_b_enabled
    server.class_b_downlink(device.dev_eui, b"scheduled", 128)

    lost = device.uplink(b"clock lost", 128.0015 + BEACONLESS_LIMIT + 10)
    server.receive(ReceivedPacket(lost.payload, lost.profile, lost.end_time))
    assert not registration.class_b_enabled
    assert not device.class_b_enabled(lost.start_time)
    with pytest.raises(ValueError, match="synchronization"):
        server.class_b_downlink(device.dev_eui, b"too late", 7424)


def test_ping_periodicity_change_temporarily_disables_class_b():
    device = activated("B")
    device.ping_acknowledged = True
    device.receive(encode_beacon(128), BEACON, 128.0015)
    device.periodicity = 6
    request = device.request_ping_slots(132)
    decoded = mac.read_data(device.session, request.payload, -1)
    assert not decoded.class_b
    assert not device.class_b_enabled(132)
    assert device.ping_request_pending
    answer = mac.data_frame(device.session, 0, options=b"\x10", downlink=True, port=None)
    device.receive(answer, rx1(request.profile), request.end_time + 1)
    assert device.class_b_enabled(request.end_time + 2)
    assert not device.ping_request_pending


def test_unsolicited_ping_ack_does_not_enable_class_b():
    device = activated("B")
    request = device.uplink(b"sensor", 1)
    answer = mac.data_frame(device.session, 0, options=b"\x10", downlink=True, port=None)
    device.receive(answer, rx1(request.profile), request.end_time + 1)
    assert not device.ping_acknowledged


def test_beacon_time_survives_damage_to_gateway_specific_information():
    """LoRaMacClassBRxBeacon treats the two CRC-protected portions separately."""
    device = activated("B")
    beacon = bytearray(encode_beacon(128))
    beacon[9] ^= 1
    assert device.receive(bytes(beacon), BEACON, 128.0015) == "BEACON"
    assert device.beacon_time == 128


def test_uplink_guard_uses_the_same_drifting_clock_as_beacon_reception():
    device = activated("B")
    device.clock_drift_ppm = 1000
    device.receive(encode_beacon(128), BEACON, 128.0015)
    rate = 1.001
    predicted_beacon = device.beacon_start + 128 / rate
    packet = mac.data_frame(device.session, 0, b"sensor")
    transaction_duration = device.profile.airtime(len(packet)) + 2 + device.window_tolerance
    # This would fit before an ideal-clock beacon guard, but overlaps the
    # earlier guard that the device actually predicts from its own oscillator.
    at = predicted_beacon - BEACON_GUARD / rate - transaction_duration + 0.01
    with pytest.raises(ValueError, match="beacon reservation"):
        device.uplink(b"sensor", at)
    assert device.up_counter == 0


def test_one_radio_reception_cannot_deliver_two_authenticated_frames():
    device = activated("C")
    first = mac.data_frame(device.session, 0, b"one", downlink=True)
    operation = device.begin_receive(RX2, 1, 1 + RX2.airtime(len(first)))
    assert device.finish_receive(first, operation) == "RXC"
    second = mac.data_frame(device.session, 1, b"two", downlink=True)
    with pytest.raises(ValueError, match="already delivered"):
        device.finish_receive(second, operation)
    assert device.down_counter == 0 and len(device.received) == 1
    with pytest.raises(ValueError, match="Unknown reception"):
        device.finish_receive(second, replace(operation))


def test_invalid_join_accept_cannot_mutate_session_or_replay_state():
    device = Device("joining", "A", 1, 1, bytes(16))
    request = device.join(1)
    before = (device.session, device.app_nonce, device.up_counter, device.down_counter, device.joining)
    packet = bytearray(mac.join_accept(device.app_key, 1, 0, 0x02000001))
    packet[-1] ^= 1
    with pytest.raises(ValueError):
        device.receive(bytes(packet), rx1(request.profile), request.end_time + 5)
    assert (
        device.session,
        device.app_nonce,
        device.up_counter,
        device.down_counter,
        device.joining,
    ) == before


def test_duplicate_registration_cannot_replace_live_nonce_history():
    server = NetworkServer()
    device = activated("A")
    server.register(device)
    server.devices[device.dev_eui].last_dev_nonce = 100
    with pytest.raises(ValueError, match="already registered"):
        server.register(device)
    assert server.devices[device.dev_eui].last_dev_nonce == 100


@pytest.mark.parametrize(
    "settings",
    [
        {"frequency": float("nan")},
        {"frequency": float("inf")},
        {"frequency": True},
        {"frequency": 433_175_000.5},
        {"sf": 7.5},
        {"sf": True},
        {"bandwidth": 125_000.0},
        {"sample_rate": 500_000.0},
        {"downlink": 1},
    ],
)
def test_invalid_radio_profiles_cannot_enter_native_dsp(settings):
    with pytest.raises(ValueError):
        RadioProfile(**settings)


@pytest.mark.parametrize("packet_type", [Transmission, ReceivedPacket])
@pytest.mark.parametrize("timestamp", [float("nan"), float("inf"), -1, True, "1"])
def test_invalid_packet_times_cannot_enter_radio_queues(packet_type, timestamp):
    with pytest.raises(ValueError, match="timestamp"):
        packet_type(b"radio", RadioProfile(), timestamp)


@pytest.mark.parametrize("packet_type", [Transmission, ReceivedPacket])
@pytest.mark.parametrize("payload", [b"", bytes(256), "radio", bytearray(b"radio")])
def test_radio_payload_contract_is_checked_at_construction(packet_type, payload):
    with pytest.raises(ValueError, match="payload"):
        packet_type(payload, RadioProfile(), 1.0)
