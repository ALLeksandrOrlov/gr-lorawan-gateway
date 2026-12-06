"""Parse gateway deployment settings before opening a socket or a USB device."""

import math
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .runtime import ServiceLimits


@dataclass(frozen=True)
class GatewayConfig:
    gateway_id: str = "a84041ffff000001"
    server_host: str = "127.0.0.1"
    server_port: int = 1700
    spreading_factors: tuple[int, ...] = (7, 8, 9, 10, 11, 12)
    allow_host_timing: bool = False
    sample_rate: int = 8_000_000
    center_frequency: int = 869_000_000
    device_args: dict = field(default_factory=lambda: {"driver": "hackrf"})
    rx_gains: dict = field(default_factory=lambda: {"LNA": 16, "VGA": 16, "AMP": 0})
    tx_gain: float = 0
    tx_advance: float = 0.0
    log: Path = Path("results/system/gateway.jsonl")
    iq_directory: Path | None = None
    limits: ServiceLimits = field(default_factory=ServiceLimits)

    def __post_init__(self):
        if not isinstance(self.gateway_id, str) or not re.fullmatch(r"[0-9a-fA-F]{16}", self.gateway_id):
            raise ValueError("gateway_id must be 16 hexadecimal digits")
        if not isinstance(self.server_host, str) or not self.server_host:
            raise ValueError("server_host must be nonempty")
        if type(self.server_port) is not int or not 1 <= self.server_port <= 65535:
            raise ValueError("server_port must be in 1..65535")
        if not self.spreading_factors or len(set(self.spreading_factors)) != len(self.spreading_factors):
            raise ValueError("Choose distinct spreading factors")
        if any(type(sf) is not int or sf not in range(7, 13) for sf in self.spreading_factors):
            raise ValueError("Supported spreading factors are SF7..SF12")
        if type(self.allow_host_timing) is not bool:
            raise ValueError("allow_host_timing must be a boolean")
        if type(self.sample_rate) is not int or self.sample_rate not in (
            2_000_000,
            4_000_000,
            8_000_000,
            16_000_000,
        ):
            raise ValueError("Supported SDR rates are 2, 4, 8 and 16 Msps")
        if self.center_frequency != 869_000_000:
            raise ValueError("The RU864 receiver uses a center frequency of 869000000 Hz")
        if not isinstance(self.device_args, dict) or self.device_args.get("driver") != "hackrf":
            raise ValueError("The gateway supports HackRF only")
        if set(self.device_args) - {"driver", "serial"}:
            raise ValueError("HackRF device settings support only driver and serial")
        for name in ("tx_gain", "tx_advance"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"{name} must be finite")
        if not -0.1 <= self.tx_advance <= 0.1:
            raise ValueError("tx_advance must be within +/-100 ms")
        if self.tx_gain != 0:
            raise ValueError("The tested HackRF profile fixes TX gain to zero")
        if not isinstance(self.rx_gains, dict) or any(
            isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
            for value in self.rx_gains.values()
        ):
            raise ValueError("rx_gains must map driver gain names to finite values")


def load_config(path):
    with Path(path).open("rb") as stream:
        values = tomllib.load(stream)
    if set(values) - {"gateway", "sdr", "limits"}:
        raise ValueError("Unknown gateway configuration section")
    gateway = values.get("gateway", {})
    radio = values.get("sdr", {})
    if set(gateway) & set(radio):
        raise ValueError("A setting must appear in exactly one section")
    combined = {**gateway, **radio}
    if "spreading_factors" in combined:
        combined["spreading_factors"] = tuple(combined["spreading_factors"])
    if "log" in combined:
        combined["log"] = Path(combined["log"])
    try:
        return GatewayConfig(**combined, limits=ServiceLimits(**values.get("limits", {})))
    except TypeError as exc:
        raise ValueError(f"Unknown or malformed gateway setting: {exc}") from exc
