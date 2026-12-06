"""EU433 Class B beacon and AES-derived ping slots (GPS seconds)."""

import binascii
import struct

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

BEACON_PERIOD = 128
BEACON_DELAY = 0.0015
BEACON_RESERVED = 2.120
BEACON_GUARD = 3.0
BEACONLESS_LIMIT = 7200


def crc(data):
    return struct.pack("<H", binascii.crc_hqx(data, 0))


def encode_beacon(gps_time: int, gateway_info=bytes(7)) -> bytes:
    if gps_time % BEACON_PERIOD or len(gateway_info) != 7:
        raise ValueError("Beacon requires a GPS 128-second boundary and 7-byte gateway info")
    common = bytes(2) + struct.pack("<I", gps_time & 0xFFFFFFFF)
    return common + crc(common) + gateway_info + crc(gateway_info)


def decode_beacon(packet: bytes, *, require_gateway_crc: bool = True) -> int:
    """Read the network time, optionally requiring intact gateway information.

    The common part and gateway-specific part have separate CRCs. A device can
    synchronize from the common part even if the gateway coordinates are lost;
    callers inspecting the complete beacon can retain the stricter default.
    """
    if len(packet) != 17 or packet[6:8] != crc(packet[:6]):
        raise ValueError("Invalid beacon CRC or length")
    if require_gateway_crc and packet[15:] != crc(packet[8:15]):
        raise ValueError("Invalid gateway beacon CRC")
    time = struct.unpack("<I", packet[2:6])[0]
    if time % BEACON_PERIOD:
        raise ValueError("Invalid beacon time")
    return time


def ping_slots(gps_time: int, address: int, periodicity: int, beacon_start=None):
    if not 0 <= periodicity <= 7 or gps_time % BEACON_PERIOD:
        raise ValueError("Invalid ping periodicity or beacon time")
    period = 2 ** (5 + periodicity)
    encryptor = Cipher(algorithms.AES(bytes(16)), modes.ECB()).encryptor()
    random = (
        encryptor.update(struct.pack("<II", gps_time & 0xFFFFFFFF, address) + bytes(8)) + encryptor.finalize()
    )
    offset = int.from_bytes(random[:2], "little") % period
    start = gps_time + BEACON_DELAY if beacon_start is None else beacon_start
    return [start + BEACON_RESERVED + (offset + n * period) * 0.030 for n in range(2 ** (7 - periodicity))]
