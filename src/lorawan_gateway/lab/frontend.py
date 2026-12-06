"""One half-duplex end-device radio, with explicit occupation and settling time.

Times are in the lab clock. The MAC supplies a listening plan; incoming packets
cannot select the tuning. A reception occupies the radio even if its MIC fails.
"""

import math
from dataclasses import dataclass

from ..radio import RadioProfile


@dataclass(frozen=True)
class RadioState:
    mode: str
    profile: RadioProfile | None = None
    slot: str | None = None


@dataclass(frozen=True)
class RadioOperation:
    start: float
    end: float
    state: RadioState
    interrupted: bool = False


class SingleRadio:
    def __init__(self, settling_time=0.001):
        if not math.isfinite(settling_time) or settling_time < 0:
            raise ValueError("Invalid radio settling time")
        self.settling_time = settling_time
        self.operations: list[RadioOperation] = []

    def occupied(self, at):
        for op in reversed(self.operations):
            if op.start <= at < op.end:
                return op.state
            if op.start - self.settling_time <= at < op.start:
                return RadioState("TUNING", op.state.profile)
            if op.end <= at < op.end + self.settling_time:
                return RadioState("TUNING")
        return None

    def reserve(self, start, end, state, *, interrupted=False):
        """Reserve actual RF occupation, including an optional early RX cutoff.

        An interrupted reception frees the radio at ``end`` but cannot deliver
        a MAC frame. The end-device chooses that cutoff from its listening plan.
        """
        if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end <= start:
            raise ValueError("Invalid radio operation interval")
        if any(
            start < op.end + self.settling_time and end + self.settling_time > op.start
            for op in self.operations
        ):
            raise ValueError("Device radio is busy")
        op = RadioOperation(start, end, state, interrupted)
        self.operations.append(op)
        return op
