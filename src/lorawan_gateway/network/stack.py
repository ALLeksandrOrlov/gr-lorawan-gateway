"""Manage only this project's Compose stack and its private bootstrap files."""

import json
import math
import os
import secrets
import subprocess
import time
import tomllib
from pathlib import Path

DEFAULT_STATE_DIRECTORY = Path("results/network")


def private_json(path: Path, value: dict) -> None:
    """Atomically replace a private state document; keys never pass through stdout."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(6)}")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as output:
            json.dump(value, output, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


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


def _is_checkout(path: Path) -> bool:
    """Require both deployment and package identity before choosing a project."""
    if not (path / "deployment/chirpstack/compose.yaml").is_file():
        return False
    try:
        with (path / "pyproject.toml").open("rb") as source:
            project = tomllib.load(source).get("project", {})
    except (OSError, ValueError):
        return False
    return isinstance(project, dict) and project.get("name") == "gnuradio-lorawan-gateway"


def project_root() -> Path:
    """Find deployment files from an explicit root, a checkout cwd or editable install."""
    selected = os.environ.get("LWG_PROJECT_ROOT")
    if selected is not None:
        path = Path(selected).expanduser().resolve()
        if not _is_checkout(path):
            raise FileNotFoundError("LWG_PROJECT_ROOT is not a gr-lorawan-gateway checkout")
        return path
    cwd = Path.cwd().resolve()
    for path in (cwd, *cwd.parents, *Path(__file__).resolve().parents):
        if _is_checkout(path):
            return path
    raise FileNotFoundError("Run deployment commands from a source checkout or set LWG_PROJECT_ROOT")


def compose_command(state_directory: Path = DEFAULT_STATE_DIRECTORY) -> list[str]:
    """Resolve the checked-out deployment explicitly, avoiding ambient Compose projects."""
    configuration = project_root() / "deployment/chirpstack/compose.yaml"
    environment = Path(state_directory).resolve() / "stack.env"
    if not environment.is_file():
        raise FileNotFoundError("Initialize the stack before running Compose")
    return [
        "docker",
        "compose",
        "--project-name",
        "gr-lorawan",
        "--env-file",
        str(environment),
        "--file",
        str(configuration),
    ]


def run_compose(arguments: list[str], state_directory=DEFAULT_STATE_DIRECTORY) -> int:
    """Run an explicit operation; volumes are never removed by this helper."""
    return subprocess.run(compose_command(state_directory) + arguments, check=False).returncode


def _probe_api(state_directory, endpoint, ca_file, timeout):
    """Read a real database-backed API without creating resources or token files."""
    from chirpstack_api import api

    from .provision import authenticated_client

    client = authenticated_client(
        state_directory, endpoint, ca_file=ca_file, create_api_key=False, timeout=timeout
    )
    try:
        client.call("Tenant", "List", api.ListTenantsRequest(limit=1))
    finally:
        client.close()


def wait_for_api(
    state_directory=DEFAULT_STATE_DIRECTORY, endpoint="127.0.0.1:18080", *, ca_file=None, timeout=120
):
    """Wait for authenticated API readiness; only read-only observations may retry."""
    import grpc

    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise ValueError("API readiness timeout must be finite and positive")
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("ChirpStack API did not become ready before the deadline")
        try:
            # A probe can use two RPCs (login and list). Share the remaining
            # budget so a stalled connection cannot overrun the outer deadline.
            _probe_api(state_directory, endpoint, ca_file, min(10, remaining / 2))
            return
        except grpc.RpcError as exc:
            if exc.code() not in (
                grpc.StatusCode.UNAVAILABLE,
                grpc.StatusCode.DEADLINE_EXCEEDED,
                grpc.StatusCode.INTERNAL,
                grpc.StatusCode.UNKNOWN,
            ):
                raise
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("ChirpStack API did not become ready before the deadline")
        time.sleep(min(1.0, remaining))
