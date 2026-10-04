"""Strict TOML configuration, usable without GNU Radio or SDR drivers."""

import math
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class LabConfig:
    noise_voltage: float = 0.0
    frequency_offset_hz: float = 0.0
    seed: int = 1

    def __post_init__(self):
        for name in ("noise_voltage", "frequency_offset_hz"):
            value = getattr(self, name)
            if type(value) not in (float, int) or not math.isfinite(value):
                raise ValueError(f"lab.{name} must be a finite number")
        if self.noise_voltage < 0 or type(self.seed) is not int or not 0 <= self.seed <= 2147483647:
            raise ValueError("Invalid noise_voltage or seed")


@dataclass(frozen=True)
class SDRConfig:
    backend: str = "soapy"
    device_args: dict[str, str] = field(default_factory=dict)
    sample_rate: int = 8_000_000
    center_frequency: int = 433_920_000
    channel: int = 0
    gain: float | None = None
    path: Path | None = None

    def __post_init__(self):
        if not isinstance(self.backend, str) or not self.backend:
            raise ValueError("sdr.backend must be a nonempty name")
        for name in ("sample_rate", "center_frequency", "channel"):
            value = getattr(self, name)
            if type(value) is not int or value < (0 if name == "channel" else 1):
                raise ValueError(f"Invalid sdr.{name}")
        if not isinstance(self.device_args, dict) or any(
            not isinstance(k, str) or not isinstance(v, str) for k, v in self.device_args.items()
        ):
            raise ValueError("sdr.device_args must contain string keys and values")
        if self.gain is not None and (type(self.gain) not in (int, float) or not math.isfinite(self.gain)):
            raise ValueError("sdr.gain must be a finite number")
        if self.path is not None and not isinstance(self.path, Path):
            raise ValueError("sdr.path must be a path")
        if self.backend == "file" and self.path is None:
            raise ValueError("File backend requires sdr.path")


@dataclass(frozen=True)
class Config:
    lab: LabConfig = field(default_factory=LabConfig)
    sdr: SDRConfig = field(default_factory=SDRConfig)


def load_config(path: Path | str) -> Config:
    path = Path(path)
    with path.open("rb") as stream:
        data = tomllib.load(stream)
    if unknown := set(data) - {"lab", "sdr"}:
        raise ValueError(f"Unknown configuration sections: {sorted(unknown)}")
    lab, sdr = data.get("lab", {}), data.get("sdr", {})
    if not isinstance(lab, dict) or not isinstance(sdr, dict):
        raise ValueError("lab and sdr must be TOML tables")
    if "path" in sdr:
        if not isinstance(sdr["path"], str):
            raise ValueError("sdr.path must be a string")
        sdr["path"] = (path.resolve().parent / Path(sdr["path"]).expanduser()).resolve()
    try:
        return Config(LabConfig(**lab), SDRConfig(**sdr))
    except TypeError as exc:
        raise ValueError(f"Unknown configuration field: {exc}") from exc
