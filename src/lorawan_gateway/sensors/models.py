"""Deterministic application models; no model opens a device or keeps a clock."""

import math
import random
from dataclasses import dataclass

from .codec import integer


@dataclass(frozen=True)
class Temperature:
    """A smooth temperature trend plus repeatable, bounded measurement noise."""

    baseline: int = 2200
    amplitude: int = 200
    period_samples: int = 24
    noise: int = 10
    seed: int = 1

    def __post_init__(self):
        integer(self.baseline, "temperature baseline", -5000, 15000)
        integer(self.amplitude, "temperature amplitude", 0, 10000)
        integer(self.period_samples, "temperature period_samples", 1, 1000000)
        integer(self.noise, "temperature noise", 0, 10000)
        integer(self.seed, "seed", 0, 2**32 - 1)

    def sample(self, sequence):
        # Seeding each sample makes resume and dry-run independent of how many
        # other devices or simulations were run in this Python process.
        noise = random.Random(f"{self.seed}:{sequence}").randint(-self.noise, self.noise)
        return (
            round(self.baseline + self.amplitude * math.sin(2 * math.pi * sequence / self.period_samples))
            + noise
        )


@dataclass(frozen=True)
class Counter:
    """A meter whose absolute reading grows at every generated observation."""

    start: int = 0
    step: int = 1
    seed: int = 1

    def __post_init__(self):
        integer(self.start, "counter start", 0, 2**31 - 1)
        integer(self.step, "counter step", 0, 2**31 - 1)
        integer(self.seed, "seed", 0, 2**32 - 1)

    def sample(self, sequence):
        return integer(self.start + self.step * sequence, "counter reading", 0, 2**31 - 1)


@dataclass(frozen=True)
class Contact:
    """A contact changes between closed and open after a configured sample count."""

    initial: int = 0
    toggle_every: int = 3
    seed: int = 1

    def __post_init__(self):
        integer(self.initial, "contact initial", 0, 1)
        integer(self.toggle_every, "contact toggle_every", 1, 1000000)
        integer(self.seed, "seed", 0, 2**32 - 1)

    def sample(self, sequence):
        return (self.initial + sequence // self.toggle_every) % 2


MODEL_FACTORIES = {"temperature": Temperature, "counter": Counter, "contact": Contact}


def create_model(name, *, seed=1, parameters=None):
    """Construct one model per node; unknown settings are configuration errors."""
    if name not in MODEL_FACTORIES:
        raise ValueError(f"Unknown sensor model {name!r}; choose {', '.join(MODEL_FACTORIES)}")
    arguments = dict(parameters or {})
    if "seed" in arguments:
        raise ValueError("Model seed belongs in the device configuration")
    try:
        return MODEL_FACTORIES[name](seed=seed, **arguments)
    except TypeError as exc:
        raise ValueError(f"Invalid parameters for sensor model {name}: {exc}") from exc
