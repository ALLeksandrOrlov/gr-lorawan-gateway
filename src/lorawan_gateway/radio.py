"""Backend-neutral radio contracts; timestamps are seconds in one backend clock."""

import math
from dataclasses import dataclass
from numbers import Integral, Real

EU433_CHANNELS = (433_175_000, 433_375_000, 433_575_000)
RU864_CHANNELS = (868_900_000, 869_100_000)


@dataclass(frozen=True)
class RadioProfile:
    frequency: int = EU433_CHANNELS[0]
    sf: int = 7
    bandwidth: int = 125_000
    sample_rate: int = 500_000
    downlink: bool = False
    beacon: bool = False

    def __post_init__(self):
        # Reject malformed settings before they reach GNU Radio's native blocks.
        # bool is an Integral in Python, but is never a meaningful RF quantity.
        for name in ("frequency", "sf", "bandwidth", "sample_rate"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, Integral) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
            object.__setattr__(self, name, int(value))
        if not isinstance(self.downlink, bool) or not isinstance(self.beacon, bool):
            raise ValueError("downlink and beacon flags must be boolean")
        if not 7 <= self.sf <= 12:
            raise ValueError("Supported spreading factors are SF7..SF12")
        if self.bandwidth != 125_000 or self.sample_rate != 500_000:
            raise ValueError("Initial PHY profile requires BW125 and 500 ksps")
        if self.beacon and (not self.downlink or self.sf != 9):
            raise ValueError("The supported beacon profile requires downlink SF9")

    @property
    def crc(self):
        return not self.downlink

    @property
    def inverted(self):
        return self.downlink and not self.beacon

    @property
    def preamble(self):
        return 10 if self.beacon else 8

    def airtime(self, length: int) -> float:
        if isinstance(length, bool) or not isinstance(length, Integral) or not 1 <= length <= 255:
            raise ValueError("LoRa payload must contain 1..255 bytes")
        de = int((2**self.sf / self.bandwidth) >= 0.016)
        if self.beacon and length != 17:
            raise ValueError("The supported beacon format must be 17 bytes")
        crc = int(self.crc)
        payload_symbols = 8 + max(
            math.ceil(
                (8 * length - 4 * self.sf + 28 + 16 * crc - 20 * int(self.beacon)) / (4 * (self.sf - 2 * de))
            )
            * 5,
            0,
        )
        return (self.preamble + 4.25 + payload_symbols) * 2**self.sf / self.bandwidth


def _validate_packet(payload: bytes, profile: RadioProfile, timestamp: float) -> None:
    """Keep malformed packets and unordered times out of backend event queues."""
    if not isinstance(profile, RadioProfile):
        raise ValueError("Packet profile must be a RadioProfile")
    if not isinstance(payload, bytes):
        raise ValueError("Packet payload must be immutable bytes")
    profile.airtime(len(payload))
    if isinstance(timestamp, bool) or not isinstance(timestamp, Real):
        raise ValueError("RF timestamp must be a finite nonnegative number")
    try:
        valid_time = math.isfinite(timestamp) and timestamp >= 0
    except OverflowError:
        valid_time = False
    if not valid_time:
        raise ValueError("RF timestamp must be a finite nonnegative number")


@dataclass(frozen=True)
class ReceivedPacket:
    """Decoded PHY bytes and the end-of-packet time in the backend's clock."""

    payload: bytes
    profile: RadioProfile
    end_time: float

    def __post_init__(self):
        _validate_packet(self.payload, self.profile, self.end_time)


@dataclass(frozen=True)
class Transmission:
    """Immutable transmit request with a finite preamble-start timestamp."""

    payload: bytes
    profile: RadioProfile
    start_time: float

    def __post_init__(self):
        _validate_packet(self.payload, self.profile, self.start_time)

    @property
    def end_time(self):
        return self.start_time + self.profile.airtime(len(self.payload))


def rx1(profile: RadioProfile) -> RadioProfile:
    return RadioProfile(frequency=profile.frequency, sf=profile.sf, downlink=True)


RX2 = RadioProfile(frequency=434_665_000, sf=12, downlink=True)
PING = RadioProfile(frequency=434_665_000, sf=9, downlink=True)
BEACON = RadioProfile(frequency=434_665_000, sf=9, downlink=True, beacon=True)


@dataclass(frozen=True)
class RadioPlan:
    """Regional radio parameters for the receiver and its IQ regression checks.

    RX1 uses the uplink channel and data rate (RX1DROffset=0). RX2 uses DR0;
    beacons and ping slots use DR3. Channel-mask commands, ADR and regulatory
    transmit limits are separate concerns and are not implemented by this plan.
    """

    name: str
    uplink_channels: tuple[int, ...]
    center_frequency: int
    rx2: RadioProfile
    ping: RadioProfile
    beacon: RadioProfile

    def __post_init__(self):
        if not isinstance(self.name, str) or not self.name:
            raise ValueError("Radio plan requires a name")
        channels = tuple(self.uplink_channels)
        if not channels or len(set(channels)) != len(channels):
            raise ValueError("Radio plan requires distinct uplink channels")
        for frequency in (*channels, self.center_frequency):
            RadioProfile(frequency=frequency)
        object.__setattr__(self, "uplink_channels", channels)
        for profile, sf, beacon in ((self.rx2, 12, False), (self.ping, 9, False), (self.beacon, 9, True)):
            if not isinstance(profile, RadioProfile) or not profile.downlink or profile.sf != sf:
                raise ValueError("Unsupported regional receive data rate")
            if profile.beacon != beacon:
                raise ValueError("Invalid regional beacon profile")

    def uplink_profile(self, channel: int = 0, *, sf: int = 7) -> RadioProfile:
        """Select a default uplink channel; an explicit profile can select others."""
        if (
            isinstance(channel, bool)
            or not isinstance(channel, Integral)
            or not 0 <= channel < len(self.uplink_channels)
        ):
            raise ValueError("Invalid default channel index")
        return RadioProfile(frequency=self.uplink_channels[channel], sf=sf)

    def rx1(self, uplink: RadioProfile) -> RadioProfile:
        """RX1DROffset=0 is the supported default in both regional plans."""
        return rx1(uplink)


EU433 = RadioPlan("EU433", EU433_CHANNELS, 433_920_000, RX2, PING, BEACON)
RU864 = RadioPlan(
    "RU864",
    RU864_CHANNELS,
    869_000_000,
    RadioProfile(frequency=869_100_000, sf=12, downlink=True),
    RadioProfile(frequency=868_900_000, sf=9, downlink=True),
    RadioProfile(frequency=869_100_000, sf=9, downlink=True, beacon=True),
)
