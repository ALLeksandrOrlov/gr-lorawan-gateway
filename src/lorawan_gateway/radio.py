"""Backend-neutral radio contracts; timestamps are seconds in one backend clock."""

import math
from dataclasses import dataclass

EU433_CHANNELS = (433_175_000, 433_375_000, 433_575_000)


@dataclass(frozen=True)
class RadioProfile:
    frequency: int = EU433_CHANNELS[0]
    sf: int = 7
    bandwidth: int = 125_000
    sample_rate: int = 500_000
    downlink: bool = False
    beacon: bool = False

    def __post_init__(self):
        if not 7 <= self.sf <= 12:
            raise ValueError("This lab supports SF7..SF12")
        if self.bandwidth != 125_000 or self.sample_rate != 500_000:
            raise ValueError("Initial PHY profile requires BW125 and 500 ksps")
        if self.frequency <= 0:
            raise ValueError("Frequency must be positive")
        if self.beacon and (not self.downlink or self.sf != 9):
            raise ValueError("EU433 beacon requires downlink SF9")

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
        if not 1 <= length <= 255:
            raise ValueError("LoRa payload must contain 1..255 bytes")
        de = int((2**self.sf / self.bandwidth) >= 0.016)
        if self.beacon and length != 17:
            raise ValueError("EU433 beacon must be 17 bytes")
        crc = int(self.crc)
        payload_symbols = 8 + max(
            math.ceil(
                (8 * length - 4 * self.sf + 28 + 16 * crc - 20 * int(self.beacon)) / (4 * (self.sf - 2 * de))
            )
            * 5,
            0,
        )
        return (self.preamble + 4.25 + payload_symbols) * 2**self.sf / self.bandwidth


@dataclass(frozen=True)
class ReceivedPacket:
    payload: bytes
    profile: RadioProfile
    end_time: float


@dataclass(frozen=True)
class Transmission:
    payload: bytes
    profile: RadioProfile
    start_time: float

    @property
    def end_time(self):
        return self.start_time + self.profile.airtime(len(self.payload))


def rx1(profile: RadioProfile) -> RadioProfile:
    return RadioProfile(frequency=profile.frequency, sf=profile.sf, downlink=True)


RX2 = RadioProfile(frequency=434_665_000, sf=12, downlink=True)
PING = RadioProfile(frequency=434_665_000, sf=9, downlink=True)
BEACON = RadioProfile(frequency=434_665_000, sf=9, downlink=True, beacon=True)
