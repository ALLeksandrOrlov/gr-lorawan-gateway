"""Hardware-independent contracts. IQ capture is separate from timed packet TX."""

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from .iq import IQCapture


class BackendError(RuntimeError):
    """Missing driver, invalid stream, or unsupported backend operation."""


class CaptureSource(Protocol):
    """Finite, contiguous IQ capture. Does not imply LoRaWAN timed-TX support."""

    def capture(self, samples: int) -> "IQCapture": ...
