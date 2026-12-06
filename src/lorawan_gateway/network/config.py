"""Validated device identities for a ChirpStack application."""

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


def hex_identifier(value: str, length: int, label: str) -> str:
    """Require fixed-width hexadecimal text; never echo secret input on error."""
    if not isinstance(value, str) or re.fullmatch(rf"[0-9a-fA-F]{{{length}}}", value) is None:
        raise ValueError(f"{label} must contain exactly {length} hexadecimal characters")
    return value.lower()


@dataclass(frozen=True)
class DeviceRegistration:
    """OTAA identity; the root key is deliberately absent from repr/log output."""

    name: str
    dev_eui: str
    join_eui: str
    app_key: str = field(repr=False)
    device_class: str = "A"

    def __post_init__(self):
        if not isinstance(self.name, str) or not self.name.strip() or len(self.name) > 100:
            raise ValueError("Device name must contain 1..100 characters")
        for name, length in (("dev_eui", 16), ("join_eui", 16), ("app_key", 32)):
            object.__setattr__(self, name, hex_identifier(getattr(self, name), length, name))
        if self.device_class not in ("A", "C"):
            raise ValueError("The physical endpoint supports Class A or C")


def load_registrations(path: Path) -> tuple[DeviceRegistration, ...]:
    """Read private TOML [[devices]] rows for any number of compatible devices."""
    with Path(path).open("rb") as source:
        value = tomllib.load(source)
    rows = value.get("devices")
    if not isinstance(rows, list) or not rows:
        raise ValueError("Registration configuration requires [[devices]] rows")
    try:
        registrations = tuple(DeviceRegistration(**row) for row in rows)
    except TypeError as exc:
        raise ValueError("Each device needs name, dev_eui, join_eui and app_key") from exc
    if len({row.dev_eui for row in registrations}) != len(registrations):
        raise ValueError("Each DevEUI must occur once")
    return registrations


def public_bench_registrations() -> tuple[DeviceRegistration, ...]:
    """Register the two public desktop sensor identities."""
    from ..sensors.identities import bench_registrations

    return tuple(
        DeviceRegistration(
            name=f"heltec-{row['dev_eui']}",
            dev_eui=f"{row['dev_eui']:016x}",
            join_eui=f"{row['app_eui']:016x}",
            app_key=row["app_key"].hex(),
        )
        for row in bench_registrations((1, 2))
    )
