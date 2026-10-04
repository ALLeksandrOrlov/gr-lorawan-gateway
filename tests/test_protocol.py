import pytest

from lorawan_gateway import lorawan as mac
from lorawan_gateway.beacon import crc, decode_beacon, encode_beacon, ping_slots

KEY = bytes.fromhex("0102030405060708090a0b0c0d0e0f10")


def test_upstream_join_request_vector():
    # Independent known wire value published in lrwn's PhyPayload documentation.
    expected = bytes.fromhex("0001010101010101010202020202020202030309b97b32")
    assert mac.join_request(KEY, 0x0101010101010101, 0x0202020202020202, 771) == expected
    assert mac.read_join_request(KEY, expected)[2] == 771


def test_upstream_encrypted_join_accept_vector():
    packet = bytes.fromhex("2023cf335489aae3183c0be0baa8dee5f3")
    session, nonce = mac.read_join_accept(KEY, packet, 258)
    assert nonce == 65793
    assert session.address == 0x01020304
    assert session == mac.derive_session(KEY, nonce, 0x020202, 258, 0x01020304)


@pytest.mark.parametrize("downlink", [False, True])
def test_encryption_mic_replay_and_counter_rollover(downlink):
    session = mac.derive_session(KEY, 1, 0, 1, 0x02000001)
    payload = bytes(range(128))
    packet = mac.data_frame(session, 65536, payload, downlink=downlink)
    assert payload not in packet
    frame = mac.read_data(session, packet, 65535, downlink=downlink)
    assert frame.payload == payload and frame.counter == 65536
    with pytest.raises(ValueError, match="Replayed"):
        mac.read_data(session, packet, 65536, downlink=downlink)
    damaged = bytearray(packet)
    damaged[-1] ^= 1
    with pytest.raises(ValueError, match="MIC"):
        mac.read_data(session, bytes(damaged), 65535, downlink=downlink)


def test_beacon_specification_vector():
    # LoRaWAN L2 1.0.4 section 13.4 SF9 beacon encoding example.
    packet = bytes.fromhex("0000000002cca27e00012000008103de55")
    assert crc(packet[:6]) == packet[6:8]
    assert crc(packet[8:15]) == packet[15:]
    assert decode_beacon(packet) == 0xCC020000
    assert encode_beacon(0xCC020000, packet[8:15]) == packet
    with pytest.raises(ValueError, match="CRC"):
        decode_beacon(packet[:-1] + bytes([packet[-1] ^ 1]))


def test_ping_randomization_known_aes_block():
    # AES-128(key=0, block=0) = 66e94bd4ef8a2c3b884cfa59ca342b2e.
    slots = ping_slots(0, 0, 7, 0)
    assert slots == pytest.approx([2.120 + (0xE966 % 4096) * 0.030])
    slots = ping_slots(128, 0x02000001, 0)
    assert len(slots) == 128
    assert all(b - a == pytest.approx(0.960) for a, b in zip(slots, slots[1:]))
    assert slots[-1] < 128 + 128 - 3


def test_bad_join_mic():
    packet = mac.join_request(KEY, 1, 2, 3)
    with pytest.raises(ValueError, match="MIC"):
        mac.read_join_request(bytes(16), packet)
