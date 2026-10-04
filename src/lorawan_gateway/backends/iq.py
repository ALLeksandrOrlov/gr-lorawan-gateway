"""Portable finite IQ recording with explicit RF settings and timestamp origin."""

from dataclasses import dataclass
from pathlib import Path

import numpy as np


@dataclass(frozen=True)
class IQCapture:
    samples: np.ndarray
    sample_rate: float
    center_frequency: float
    start_time_ns: int | None = None

    def __post_init__(self):
        if self.samples.dtype != np.complex64 or self.samples.ndim != 1 or not len(self.samples):
            raise ValueError("IQ must be a nonempty one-dimensional complex64 array")
        if not np.isfinite(self.samples).all():
            raise ValueError("IQ contains non-finite samples")
        if not all(np.isfinite(v) and v > 0 for v in (self.sample_rate, self.center_frequency)):
            raise ValueError("Invalid IQ sample rate or center frequency")
        if self.start_time_ns is not None and type(self.start_time_ns) is not int:
            raise ValueError("IQ timestamp must be integer nanoseconds or None")

    def save(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Explicit file handle avoids numpy silently appending '.npz'.
        with path.open("wb") as stream:
            np.savez(
                stream,
                schema_version=1,
                samples=self.samples,
                sample_rate=self.sample_rate,
                center_frequency=self.center_frequency,
                has_time=self.start_time_ns is not None,
                start_time_ns=self.start_time_ns if self.start_time_ns is not None else 0,
            )

    @classmethod
    def load(cls, path):
        with np.load(path, allow_pickle=False) as data:
            if int(data["schema_version"]) != 1:
                raise ValueError("Unsupported IQ recording version")
            return cls(
                data["samples"],
                float(data["sample_rate"]),
                float(data["center_frequency"]),
                int(data["start_time_ns"]) if bool(data["has_time"]) else None,
            )
