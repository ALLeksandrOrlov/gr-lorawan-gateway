"""Logical clock and packet queue implementing the same gateway TX contract."""

import heapq
import itertools
import math

from .base import RadioCapabilities


class SimulationRadio:
    capabilities = RadioCapabilities(transmit=True, timed_transmit=True, rx_to_tx=0.001, tx_to_rx=0.001)

    def __init__(self):
        self.time = 0.0
        self.queue = []
        self.sequence = itertools.count()

    def now(self):
        return self.time

    def transmit(self, transmission):
        heapq.heappush(self.queue, (transmission.start_time, next(self.sequence), transmission))

    def advance(self, time):
        if not math.isfinite(time) or time < self.time:
            raise ValueError("Simulation time must be finite and cannot run backwards")
        self.time = time

    def pop(self):
        return heapq.heappop(self.queue)[2]
