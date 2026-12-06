"""Create persistent secrets for the ChirpStack Compose deployment."""

import os
import secrets
from pathlib import Path

DEFAULT_STATE_DIRECTORY = Path("results/network")


def initialize(state_directory: Path = DEFAULT_STATE_DIRECTORY) -> Path:
    """Create persistent Compose secrets once, without rotating an existing DB password."""
    directory = Path(state_directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "stack.env"
    values = (
        f"POSTGRES_PASSWORD={secrets.token_hex(24)}\n"
        f"CHIRPSTACK_API_SECRET={secrets.token_hex(32)}\n"
        "CHIRPSTACK_PORT=18080\nMQTT_PORT=1883\nGATEWAY_PORT=1700\n"
    )
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return path
    with os.fdopen(descriptor, "w") as output:
        output.write(values)
    return path
