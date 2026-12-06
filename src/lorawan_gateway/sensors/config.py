"""Validated fleet configuration with one serial owner per distinct endpoint."""

import math
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .codec import MAX_INTERVAL, MIN_INTERVAL, integer
from .models import create_model


@dataclass(frozen=True)
class DeviceConfig:
    name: str
    port: str
    dev_eui: str
    model: str = "temperature"
    interval_seconds: int = 60
    phase_seconds: float = 0
    activation: str = "resume"
    device_class: str = "A"
    seed: int = 1
    parameters: dict = field(default_factory=dict)
    nonce_floor: int | None = None
    credentials_file: str | None = None

    def __post_init__(self):
        if (
            not isinstance(self.name, str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", self.name) is None
        ):
            raise ValueError("Device name must contain 1..64 letters, digits, underscores or hyphens")
        if not isinstance(self.port, str) or not self.port or "\x00" in self.port:
            raise ValueError("Device port must be a nonempty serial path")
        if not isinstance(self.dev_eui, str) or re.fullmatch(r"[0-9a-fA-F]{16}", self.dev_eui) is None:
            raise ValueError("DevEUI must contain exactly 16 hexadecimal digits")
        object.__setattr__(self, "dev_eui", self.dev_eui.lower())
        integer(self.interval_seconds, "interval_seconds", MIN_INTERVAL, MAX_INTERVAL)
        _number(self.phase_seconds, "phase_seconds", 0, MAX_INTERVAL)
        if self.activation not in {"resume", "join"}:
            raise ValueError("activation must be resume or join")
        if self.device_class != "A":
            raise ValueError("The desktop radio adapter currently supports device_class A")
        if self.nonce_floor is not None:
            integer(self.nonce_floor, "nonce_floor", 0, 65534)
        if self.credentials_file is not None and (
            not isinstance(self.credentials_file, str) or not self.credentials_file
        ):
            raise ValueError("credentials_file must be a nonempty path")
        if not isinstance(self.parameters, dict):
            raise ValueError("Model parameters must be a TOML table")
        create_model(self.model, seed=self.seed, parameters=self.parameters)


@dataclass(frozen=True)
class FleetConfig:
    devices: tuple[DeviceConfig, ...]
    state_directory: Path = Path("results/sensors/state")
    journal: Path = Path("results/sensors/events.jsonl")
    initial_quiet_seconds: float = 30
    command_timeout_seconds: float = 30

    def __post_init__(self):
        if not self.devices:
            raise ValueError("Configure at least one device")
        _number(self.initial_quiet_seconds, "initial_quiet_seconds", 30, 600)
        _number(self.command_timeout_seconds, "command_timeout_seconds", 20, 120)
        for label, values in (
            ("names", [node.name for node in self.devices]),
            ("DevEUIs", [node.dev_eui for node in self.devices]),
            ("serial ports", [os.path.realpath(node.port) for node in self.devices]),
        ):
            if len(set(values)) != len(values):
                raise ValueError(f"Devices must have distinct {label}")


def _number(value, name, minimum, maximum):
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
        raise ValueError(f"{name} must be finite")
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")


def load_config(path, *, ports=None, activation=None):
    """Resolve paths beside the TOML; explicit port overrides support Linux/macOS."""
    path = Path(path).resolve()
    with path.open("rb") as stream:
        document = tomllib.load(stream)
    if set(document) - {"fleet", "devices"}:
        raise ValueError("Only [fleet] and [[devices]] tables are supported")
    settings = dict(document.get("fleet", {}))
    for key in ("state_directory", "journal"):
        value = Path(
            settings.get(key, f"../results/sensors/{'state' if key == 'state_directory' else 'events.jsonl'}")
        )
        settings[key] = value if value.is_absolute() else path.parent / value
    nodes = []
    overrides = dict(ports or {})
    for raw in document.get("devices", []):
        values = dict(raw)
        environment = values.pop("port_env", None)
        if environment is not None:
            if not isinstance(environment, str) or not environment:
                raise ValueError("port_env must name an environment variable")
            values["port"] = os.environ.get(environment, values.get("port", ""))
        if values.get("name") in overrides:
            values["port"] = overrides.pop(values["name"])
        if activation is not None:
            values["activation"] = activation
        if values.get("credentials_file") is not None:
            credentials = values["credentials_file"]
            if not isinstance(credentials, str) or not credentials:
                raise ValueError("credentials_file must be a nonempty path")
            value = Path(credentials)
            values["credentials_file"] = str(value if value.is_absolute() else path.parent / value)
        try:
            nodes.append(DeviceConfig(**values))
        except TypeError as exc:
            raise ValueError(f"Invalid device configuration: {exc}") from exc
    if overrides:
        raise ValueError(f"Port override names unknown devices: {', '.join(overrides)}")
    try:
        return FleetConfig(devices=tuple(nodes), **settings)
    except TypeError as exc:
        raise ValueError(f"Invalid fleet configuration: {exc}") from exc
