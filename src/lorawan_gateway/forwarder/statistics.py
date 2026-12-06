"""Traffic counters kept independently of UDP and radio resource lifetimes."""

from dataclasses import dataclass
from datetime import datetime, timezone


@dataclass
class GatewayStatistics:
    """Process-lifetime totals; reception and successful forwarding are distinct."""

    received: int = 0
    forwarded: int = 0
    pushes: int = 0
    push_acks: int = 0
    downlinks: int = 0

    def status(self, tx_count: int) -> dict:
        if type(tx_count) is not int or tx_count < 0:
            raise ValueError("Transmitted packet count must be nonnegative")
        return {
            "time": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S GMT"),
            "rxnb": self.received,
            "rxok": self.received,
            "rxfw": self.forwarded,
            "ackr": round(100 * self.push_acks / self.pushes, 1) if self.pushes else 0.0,
            "dwnb": self.downlinks,
            "txnb": tx_count,
        }
