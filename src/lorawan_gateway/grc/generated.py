"""Compile the canonical receiver once per process, then load its hierarchy.

Each process gets a private output directory. Generated modules are never reused
from an earlier run, so the shipped GRC is always the source of the receiver.
"""

import copy
import importlib.util
import os
import re
import subprocess
import sys
import tempfile
import threading
from functools import lru_cache
from pathlib import Path

import yaml

from . import resource_directory

_generation_lock = threading.Lock()


def receiver_class():
    """Share one generated class across all receive branches in this process."""
    with _generation_lock:
        return _generate_class("lora_rx")


def gateway_class(channel_count, spreading_factors):
    """Compile the visible bank for the requested laboratory or hardware plan."""
    with _generation_lock:
        return _generate_class("gateway_rx", channel_count, tuple(spreading_factors))


def _specialize_bank(source, output, channel_count, spreading_factors):
    """Repeat the drawn channel pattern for alternate lab plans.

    The production two-channel/SF7–12 graph is compiled unchanged. Other plans
    use the same drawn blocks and arrows, with unused SF branches removed.
    """
    graph = yaml.safe_load(source.read_text())
    blocks = graph["blocks"]
    connections = graph["connections"]
    template = [block for block in blocks if block["name"].startswith("ch0_")]
    template_connections = [
        edge for edge in connections if any(str(v).startswith("ch0_") for v in (edge[0], edge[2]))
    ]
    for channel in range(2, channel_count):
        for block in template:
            clone = copy.deepcopy(block)
            clone["name"] = clone["name"].replace("ch0_", f"ch{channel}_")
            clone["parameters"] = {
                key: str(value).replace("frequencies[0]", f"frequencies[{channel}]")
                for key, value in clone["parameters"].items()
            }
            blocks.append(clone)
        connections.extend(
            [[str(value).replace("ch0_", f"ch{channel}_") for value in edge] for edge in template_connections]
        )
    for block in blocks:
        if block["name"] == "frequencies":
            block["parameters"]["value"] = repr(
                tuple(
                    int(869_000_000 + (channel - (channel_count - 1) / 2) * 200_000)
                    for channel in range(channel_count)
                )
            )
    selected = []
    for block in blocks:
        match = re.fullmatch(r"ch(\d+)_(?:sf(\d+)_(?:rx|collector)|filter)", block["name"])
        if match and (
            int(match[1]) >= channel_count or (match[2] and int(match[2]) not in spreading_factors)
        ):
            continue
        selected.append(block)
    names = {block["name"] for block in selected}
    graph["blocks"] = selected
    graph["connections"] = [edge for edge in connections if edge[0] in names and edge[2] in names]
    destination = output / "gateway_rx.grc"
    destination.write_text(yaml.safe_dump(graph, sort_keys=False, allow_unicode=True))
    return destination


@lru_cache(maxsize=None)
def _generate_class(graph_name, channel_count=None, spreading_factors=()):
    """Generate before starting the RX stream, retaining source files for tracebacks."""
    root = Path(os.environ.get("LWG_GENERATED_DIRECTORY", ".grc-generated")).resolve()
    root.mkdir(parents=True, exist_ok=True)
    workspace = tempfile.TemporaryDirectory(prefix="receiver-", dir=root)
    output = Path(workspace.name)
    resources = resource_directory()
    environment = os.environ.copy()
    environment["GRC_BLOCKS_PATH"] = os.pathsep.join(
        filter(None, (str(resources / "blocks"), environment.get("GRC_BLOCKS_PATH")))
    )
    for name in ("STATE", "CONFIG", "CACHE"):
        environment[f"XDG_{name}_HOME"] = str(output / name.lower())
    source = resources / f"hier/{graph_name}.grc"
    if graph_name == "gateway_rx" and (channel_count != 2 or spreading_factors != tuple(range(7, 13))):
        source = _specialize_bank(source, output, channel_count, spreading_factors)
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "from gnuradio.grc.compiler import main; main()",
                "-o",
                str(output),
                str(source),
            ],
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode:
            raise RuntimeError(f"Cannot generate LoRa receiver from GRC:\n{result.stdout}\n{result.stderr}")
        spec = importlib.util.spec_from_file_location(
            f"lwg_generated_{graph_name}", output / f"{graph_name}.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        # Keep the private directory alive for the generated class's lifetime.
        hierarchy = getattr(module, graph_name)
        hierarchy._generated_workspace = workspace
        return hierarchy
    except BaseException:
        workspace.cleanup()
        raise
