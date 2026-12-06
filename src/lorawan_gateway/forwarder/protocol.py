"""Validated LoRa packet metadata at the Semtech UDP boundary.

Only PHY frames cross this boundary. Device keys, LoRaWAN message parsing and
application payload interpretation belong to the network server and devices.
"""

import base64
import binascii
import json
import math
import re
from dataclasses import dataclass

from ..radio import RU864_CHANNELS, RadioProfile, ReceivedPacket
from .clock import GatewayClock, finite_time

MAX_DATAGRAM = 4096
TX_ERRORS = frozenset(
    {
        "NONE",
        "TOO_LATE",
        "TOO_EARLY",
        "COLLISION_PACKET",
        "COLLISION_BEACON",
        "TX_FREQ",
        "TX_POWER",
        "GPS_UNLOCKED",
        "INTERNAL_ERROR",
        "QUEUE_FULL",
        "DUTY_CYCLE_OVERFLOW",
    }
)


class DownlinkRejected(ValueError):
    """A request cannot be represented by the advertised radio capabilities.

    ``INTERNAL_ERROR`` is the ChirpStack extension for malformed or unsupported
    requests; the classic Semtech errors have no general validation category.
    Gateway Bridge recognizes this value and reports a failed scheduling attempt.
    """

    def __init__(self, error: str, reason: str):
        super().__init__(reason)
        self.error = error


@dataclass(frozen=True)
class Uplink:
    """A CRC-valid frame and its estimated end time in the gateway host clock."""

    payload: bytes
    profile: RadioProfile
    end_time: float
    rssi: float | None = None
    snr: float | None = None
    channel: int = 0

    def __post_init__(self):
        ReceivedPacket(self.payload, self.profile, self.end_time)
        if self.profile.downlink:
            raise ValueError("Forwarded uplinks require an uplink radio profile")
        if type(self.channel) is not int or not 0 <= self.channel <= 255:
            raise ValueError("Receive channel must be an integer in 0..255")
        for value in (self.rssi, self.snr):
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
            ):
                raise ValueError("Signal measurements must be finite or absent")

    def rxpk(self, clock: GatewayClock) -> dict:
        fields = {
            "tmst": clock.to_tmst(self.end_time),
            "freq": self.profile.frequency / 1_000_000,
            "chan": self.channel,
            "rfch": 0,
            "stat": 1,
            "modu": "LORA",
            "datr": f"SF{self.profile.sf}BW{self.profile.bandwidth // 1000}",
            "codr": "4/5",
            "size": len(self.payload),
            "data": base64.b64encode(self.payload).decode("ascii"),
        }
        # Omission means unavailable. Zero would be a fabricated measurement;
        # server-side ADR must remain disabled until metrics are validated.
        if self.rssi is not None:
            fields["rssi"] = round(self.rssi)
        if self.snr is not None:
            fields["lsnr"] = round(self.snr, 1)
        return fields


@dataclass(frozen=True)
class Downlink:
    """A validated request; immediate transmission still needs radio preparation.

    ``start_time=None`` delegates earliest feasible scheduling to the runtime.
    A transport acknowledgement reports queue acceptance, never RF completion
    or device reception. ``request_id`` disambiguates reused 16-bit UDP tokens.
    """

    token: bytes
    payload: bytes
    profile: RadioProfile
    start_time: float | None
    power_dbm: int
    received_at: float
    request_id: int = 0


def _invalid(reason: str):
    raise DownlinkRejected("INTERNAL_ERROR", reason)


def _object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            _invalid("Duplicate JSON field")
        value[key] = item
    return value


def _packet(document: bytes) -> dict:
    if not isinstance(document, bytes) or not 0 < len(document) <= MAX_DATAGRAM - 4:
        _invalid("Downlink JSON exceeds the bounded datagram")
    try:
        value = json.loads(
            document, object_pairs_hook=_object, parse_constant=lambda _: _invalid("Nonfinite JSON")
        )
    except (ValueError, UnicodeError, RecursionError) as exc:
        _invalid(f"Invalid downlink JSON: {exc}")
    if not isinstance(value, dict) or not isinstance(value.get("txpk"), dict):
        _invalid("Expected one txpk object")
    return value["txpk"]


def _profile(packet, allowed_frequencies) -> RadioProfile:
    frequency = packet.get("freq")
    if isinstance(frequency, bool) or not isinstance(frequency, (int, float)) or not 0 < frequency <= 100_000:
        raise DownlinkRejected("TX_FREQ", "Invalid transmit frequency")
    hz = round(frequency * 1_000_000)
    if hz not in allowed_frequencies or abs(frequency * 1_000_000 - hz) > 0.01:
        raise DownlinkRejected("TX_FREQ", "Transmit frequency is outside the configured channels")
    datarate = packet.get("datr")
    match = re.fullmatch(r"SF(7|8|9|10|11|12)BW125", datarate) if isinstance(datarate, str) else None
    if packet.get("modu") != "LORA" or match is None or packet.get("codr") != "4/5":
        _invalid("Supported PHY is LoRa SF7..SF12, BW125, CR4/5")
    if packet.get("ipol") is not True or packet.get("ncrc", True) is not True:
        _invalid("LoRaWAN downlink requires inverted IQ and disabled PHY CRC")
    preamble, chain = packet.get("prea", 8), packet.get("rfch", 0)
    if type(preamble) is not int or preamble != 8 or type(chain) is not int or chain != 0:
        _invalid("Supported downlink uses preamble 8 and RF chain 0")
    if packet.get("nhdr", False) is not False:
        _invalid("Supported downlink uses an explicit LoRa header")
    return RadioProfile(frequency=hz, sf=int(match[1]), downlink=True)


def _payload(packet) -> bytes:
    size, data = packet.get("size"), packet.get("data")
    if type(size) is not int or not 1 <= size <= 255 or not isinstance(data, str) or len(data) > 344:
        _invalid("Downlink payload requires 1..255 bytes and a base64 string")
    try:
        decoded = base64.b64decode(data + "=" * (-len(data) % 4), validate=True)
    except (ValueError, binascii.Error) as exc:
        _invalid(f"Invalid base64 payload: {exc}")
    if len(decoded) != size:
        _invalid("Decoded payload does not match its declared size")
    return decoded


def _start_time(packet, clock, now, max_ahead) -> float | None:
    immediate = packet.get("imme", False)
    if not isinstance(immediate, bool):
        _invalid("Immediate flag must be boolean")
    if immediate:
        return None
    if "tmms" in packet:
        raise DownlinkRejected("GPS_UNLOCKED", "This gateway has no GPS time source")
    try:
        start = clock.from_tmst(packet.get("tmst"), now=now)
    except ValueError as exc:
        _invalid(str(exc))
    if start < now:
        raise DownlinkRejected("TOO_LATE", "Requested preamble start is in the past")
    if start - now > max_ahead:
        raise DownlinkRejected("TOO_EARLY", "Requested preamble start exceeds the scheduling horizon")
    return start


def parse_downlink(
    document: bytes,
    *,
    token: bytes,
    clock: GatewayClock,
    now: float,
    allowed_frequencies=RU864_CHANNELS,
    tx_powers=(2,),
    max_ahead=30.0,
) -> Downlink:
    """Reject unsupported requests before any radio preparation or RF activity."""
    finite_time(now)
    if not 0 < finite_time(max_ahead) <= 60:
        raise ValueError("Downlink scheduling horizon must lie in (0, 60] seconds")
    if not isinstance(token, bytes) or len(token) != 2:
        raise ValueError("UDP token must contain two bytes")
    packet = _packet(document)
    profile = _profile(packet, allowed_frequencies)
    power = packet.get("powe")
    if type(power) is not int or power not in tx_powers:
        raise DownlinkRejected("TX_POWER", "Requested TX power is not configured")
    payload = _payload(packet)
    start = _start_time(packet, clock, now, max_ahead)
    return Downlink(token, payload, profile, start, power, now)
