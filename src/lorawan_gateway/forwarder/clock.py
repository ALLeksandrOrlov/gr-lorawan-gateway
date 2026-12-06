"""A gateway-lifetime microsecond counter independent of SDR receive epochs.

Semtech UDP carries only the low 32 bits. Uplink timestamps describe the end
of a frame; downlink timestamps describe the start of its preamble. The same
conversion is used in both directions without pretending that a host clock is
a hardware timestamp or a GPS clock.
"""

import math
import secrets
import time
from dataclasses import dataclass, field

MODULUS = 2**32
HALF_PERIOD = MODULUS // 2


def finite_time(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("Time must be a finite nonnegative number")
    if not math.isfinite(value) or value < 0:
        raise ValueError("Time must be a finite nonnegative number")
    return float(value)


@dataclass(frozen=True)
class GatewayClock:
    """Keep one instance for the entire forwarder process, including RX restarts.

    A fresh random origin counter on process restart helps reject stale server
    requests. It does not authenticate requests or provide synchronization.
    Resolving the closest wrap is unambiguous within half a counter period;
    the downstream parser imposes a much shorter scheduling horizon.
    """

    origin: float = field(default_factory=time.monotonic)
    initial_tmst: int = field(default_factory=lambda: secrets.randbits(32))

    def __post_init__(self):
        finite_time(self.origin)
        if type(self.initial_tmst) is not int or not 0 <= self.initial_tmst < MODULUS:
            raise ValueError("Initial counter must be uint32")

    def _counter(self, timestamp: float) -> int:
        return self.initial_tmst + round((finite_time(timestamp) - self.origin) * 1_000_000)

    def to_tmst(self, timestamp: float) -> int:
        return self._counter(timestamp) % MODULUS

    def from_tmst(self, timestamp: int, *, now: float) -> float:
        if type(timestamp) is not int or not 0 <= timestamp < MODULUS:
            raise ValueError("Semtech timestamp must be uint32")
        counter = self._counter(now)
        delta = (timestamp - counter + HALF_PERIOD) % MODULUS - HALF_PERIOD
        return self.origin + (counter + delta - self.initial_tmst) / 1_000_000
