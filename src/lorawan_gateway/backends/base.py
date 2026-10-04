"""Hardware-independent contracts. IQ capture is separate from timed packet TX."""

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from ..radio import Transmission

if TYPE_CHECKING:
    from .iq import IQCapture


@dataclass(frozen=True)
class RadioCapabilities:
    """Only advertise capabilities established by the backend, never by brand."""

    transmit: bool = False
    timed_transmit: bool = False
    full_duplex: bool = False
    min_lead_time: float = 0.010

    def __post_init__(self):
        if not math.isfinite(self.min_lead_time) or self.min_lead_time < 0:
            raise ValueError("Backend lead time must be finite and nonnegative")
        if self.timed_transmit and not self.transmit:
            raise ValueError("Timed TX requires TX support")


class RadioBackend(Protocol):
    capabilities: RadioCapabilities

    def now(self) -> float: ...
    def transmit(self, transmission: Transmission) -> None: ...


class BackendError(RuntimeError):
    """Missing driver, invalid stream, or unsupported backend operation."""


class CaptureSource(Protocol):
    """Finite, contiguous IQ capture. Does not imply LoRaWAN timed-TX support."""

    def capture(self, samples: int) -> "IQCapture": ...
