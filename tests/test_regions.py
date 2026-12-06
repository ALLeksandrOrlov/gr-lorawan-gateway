"""Regional defaults and negotiated timing, including the RU864 beacon/ping split."""

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from lorawan_gateway import lorawan as mac
from lorawan_gateway.backends.base import RadioCapabilities
from lorawan_gateway.beacon import encode_beacon, ping_slots
from lorawan_gateway.gateway import Gateway
from lorawan_gateway.lab.devices import Device
from lorawan_gateway.lab.server import NetworkServer
from lorawan_gateway.radio import BEACON, EU433, PING, RU864, RX2, RadioProfile, ReceivedPacket

KEY = bytes.fromhex("0102030405060708090a0b0c0d0e0f10")


class RecordingRadio:
    capabilities = RadioCapabilities(transmit=True, timed_transmit=True)

    def __init__(self):
        self.sent = []

    def now(self):
        return 0

    def transmit(self, transmission):
        self.sent.append(transmission)


def server_with_radio(**settings):
    server = NetworkServer(**settings)
    radio = RecordingRadio()
    server.gateway = Gateway(radio, server.receive)
    return server, radio


def test_default_profiles_preserve_eu433_and_ru864_defaults_follow_rp002():
    assert EU433.uplink_channels == (433_175_000, 433_375_000, 433_575_000)
    assert (EU433.rx2, EU433.ping, EU433.beacon) == (RX2, PING, BEACON)
    assert Device("default", "A", 1, 1, KEY).profile == RadioProfile()
    # RP002-1.0.5, 3.13: unlike EU433, RU864 uses distinct beacon/ping frequencies.
    assert RU864.uplink_channels == (868_900_000, 869_100_000)
    assert (RU864.rx2.frequency, RU864.rx2.sf) == (869_100_000, 12)
    assert (RU864.beacon.frequency, RU864.beacon.sf) == (869_100_000, 9)
    assert (RU864.ping.frequency, RU864.ping.sf) == (868_900_000, 9)
    assert Device("ru", "A", 1, 1, KEY, radio_plan=RU864).profile.frequency == 868_900_000


@pytest.mark.parametrize("delay", [1, 5, 15])
def test_receive_delay_is_encoded_in_the_join_accept_wire_field(delay):
    packet = mac.join_accept(KEY, 1, 0, 0x02000001, receive_delay=delay)
    # Inspect RXDelay directly after AES encryption, independently of our decoder.
    # JoinAccept's network-side encryption uses the AES decrypt operation.
    encryptor = Cipher(algorithms.AES(KEY), modes.ECB()).encryptor()
    plain = encryptor.update(packet[1:]) + encryptor.finalize()
    assert plain[11] == delay
    assert mac.read_join_accept_settings(KEY, packet, 0).receive_delay == delay


def test_wire_zero_receive_delay_means_one_second():
    # Independent lrwn JoinAccept vector uses RXDelay=0.
    packet = bytes.fromhex("2023cf335489aae3183c0be0baa8dee5f3")
    assert mac.read_join_accept_settings(KEY, packet, 258).receive_delay == 1


@pytest.mark.parametrize("delay", [0, 16, -1, 2.5, True])
def test_invalid_receive_delay_is_rejected_before_encoding(delay):
    with pytest.raises(ValueError, match="receive_delay"):
        NetworkServer(receive_delay=delay)
    with pytest.raises(ValueError, match="receive_delay"):
        mac.join_accept(KEY, 1, 0, 0x02000001, receive_delay=delay)


@pytest.mark.parametrize("plan", [EU433, RU864], ids=lambda plan: plan.name)
def test_otaa_negotiates_data_delay_without_changing_join_windows(plan):
    server, radio = server_with_radio(radio_plan=plan, receive_delay=5)
    device = Device("joining", "A", 1, 1, KEY, radio_plan=plan)
    server.register(device)
    request = device.join(1)
    server.receive(ReceivedPacket(request.payload, request.profile, request.end_time))
    answer = radio.sent[-1]
    assert answer.start_time == pytest.approx(request.end_time + 5)
    assert device.receive(answer.payload, answer.profile, answer.start_time) == "RX1"
    assert device.receive_delay == 5
    uplink = device.uplink(b"application", 20)
    assert device.receive_slot(plan.rx1(uplink.profile), uplink.end_time + 1) is None
    assert device.receive_slot(plan.rx1(uplink.profile), uplink.end_time + 5) == "RX1"
    assert device.receive_slot(plan.rx2, uplink.end_time + 6) == "RX2"
    with pytest.raises(ValueError, match="windows are still pending"):
        device.uplink(b"too soon", uplink.end_time + 3)
    server.receive(ReceivedPacket(uplink.payload, uplink.profile, uplink.end_time))
    assert radio.sent[-1].start_time == pytest.approx(uplink.end_time + 5)
    # Rejoining must retain the fixed 5/6-second windows as well.
    rejoin = device.join(40)
    assert device.receive_slot(plan.rx1(rejoin.profile), rejoin.end_time + 5) == "RX1"
    assert device.receive_slot(plan.rx2, rejoin.end_time + 6) == "RX2"


def test_ru864_rx2_fallback_uses_configured_delay_and_channel():
    server, radio = server_with_radio(radio_plan=RU864, receive_delay=5)
    server.processing_delay = 5.1
    server.reply(ReceivedPacket(bytes(17), RU864.uplink_profile(), 10), bytes(17))
    assert radio.sent[-1].start_time == 16
    assert radio.sent[-1].profile == RU864.rx2
    # Processing time does not move join receive opportunities.
    server.reply(ReceivedPacket(bytes(17), RU864.uplink_profile(), 30), bytes(17), join=True)
    assert radio.sent[-1].start_time == 36


def test_real_endpoint_registration_requires_no_simulated_device():
    server, radio = server_with_radio(radio_plan=RU864, receive_delay=3)
    registration = server.register_credentials(dev_eui=2, app_eui=1, app_key=KEY, address=0x02000042)
    raw = mac.join_request(KEY, 1, 2, 0)
    server.receive(ReceivedPacket(raw, RU864.uplink_profile(), 10))
    answer = mac.read_join_accept_settings(KEY, radio.sent[-1].payload, 0)
    assert answer.session.address == 0x02000042
    assert answer.session == registration.session
    assert answer.receive_delay == 3
    with pytest.raises(ValueError, match="DevEUI"):
        server.register_credentials(dev_eui=2, app_eui=1, app_key=KEY)
    with pytest.raises(ValueError, match="DevAddr"):
        server.register_credentials(dev_eui=3, app_eui=1, app_key=KEY, address=0x02000042)
    with pytest.raises(ValueError, match="radio plans differ"):
        server.register(Device("wrong region", "A", 4, 1, KEY))


def test_ru864_class_b_and_c_use_distinct_regional_receive_profiles():
    server, radio = server_with_radio(radio_plan=RU864)
    device = Device("B", "B", 1, 1, KEY, radio_plan=RU864)
    device.session = mac.derive_session(KEY, 1, 0, 0, 0x02000001)
    device.ping_acknowledged = True
    assert device.receive(encode_beacon(128), RU864.beacon, 128.0015) == "BEACON"
    slot = ping_slots(128, device.session.address, device.periodicity)[0]
    assert device.receive_slot(RU864.ping, slot) == "PING"
    assert device.receive_slot(RU864.beacon, slot) is None
    registration = server.register(device)
    registration.session = device.session
    registration.periodicity = device.periodicity
    registration.class_b_enabled = True
    server.beacon(128)
    server.class_b_downlink(device.dev_eui, b"ping", 128)
    assert radio.sent[0].profile == RU864.beacon
    assert radio.sent[1].profile == RU864.ping
    continuous = Device("C", "C", 2, 1, KEY, radio_plan=RU864)
    continuous.session = mac.derive_session(KEY, 2, 0, 0, 0x02000002)
    assert continuous.radio_state(0).profile == RU864.rx2
    registration = server.register(continuous)
    registration.session = continuous.session
    server.class_c_downlink(continuous.dev_eui, b"continuous", 200)
    assert radio.sent[-1].profile == RU864.rx2


def test_long_receive_delay_applies_to_class_c_priority_and_class_b_reservation():
    continuous = Device("C", "C", 1, 1, KEY, radio_plan=RU864, receive_delay=5)
    continuous.session = mac.derive_session(KEY, 1, 0, 0, 0x02000001)
    uplink = continuous.uplink(b"request", 1)
    assert continuous.receive_slot(RU864.rx2, uplink.end_time + 1) == "RXC"
    assert continuous.receive_slot(RU864.rx1(uplink.profile), uplink.end_time + 5) == "RX1"
    assert continuous.receive_slot(RU864.rx2, uplink.end_time + 6) == "RX2"

    scheduled = Device("B", "B", 2, 1, KEY, radio_plan=RU864, receive_delay=5)
    scheduled.session = mac.derive_session(KEY, 2, 0, 0, 0x02000002)
    scheduled.receive(encode_beacon(128), RU864.beacon, 128.0015)
    # The next beacon's guard starts at 253.0015 s. A six-second transaction
    # crosses it, although the default two-second transaction would finish.
    with pytest.raises(ValueError, match="beacon reservation"):
        scheduled.uplink(b"request", 247.5)


@pytest.mark.radio
def test_ru864_iq_exchange_uses_one_center_frequency_and_negotiated_delay():
    from lorawan_gateway.lab.simulation import Simulation

    device = Device("ru-node", "A", 1, 1, KEY, radio_plan=RU864)
    simulation = Simulation([device], radio_plan=RU864, receive_delay=3, spreading_factors=(7,))
    simulation.uplink(device, device.join(1))
    assert device.session is not None and device.receive_delay == 3
    simulation.uplink(device, device.uplink(b"RU864", simulation.now() + 1))
    assert bytes.fromhex(device.received[-1]["payload"]) == b"echo:RU864"
    assert simulation.medium.center_frequency == 869_000_000
    assert simulation.receiver_plan["center_frequency"] == 869_000_000
