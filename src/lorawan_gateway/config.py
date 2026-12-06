"""Strict TOML configuration, usable without GNU Radio or SDR drivers."""

import math
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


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
    sdr: SDRConfig = field(default_factory=SDRConfig)


def load_config(path: Path | str) -> Config:
    path = Path(path)
    with path.open("rb") as stream:
        data = tomllib.load(stream)
    if unknown := set(data) - {"sdr"}:
        raise ValueError(f"Unknown configuration sections: {sorted(unknown)}")
    sdr = data.get("sdr", {})
    if not isinstance(sdr, dict):
        raise ValueError("sdr must be a TOML table")
    if "path" in sdr:
        if not isinstance(sdr["path"], str):
            raise ValueError("sdr.path must be a string")
        sdr["path"] = (path.resolve().parent / Path(sdr["path"]).expanduser()).resolve()
    try:
        return Config(SDRConfig(**sdr))
    except TypeError as exc:
        raise ValueError(f"Unknown configuration field: {exc}") from exc
