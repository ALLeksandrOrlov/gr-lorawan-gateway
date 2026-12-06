"""Launch Companion with packaged block definitions; no global settings edits."""

import argparse
import os
import subprocess
import sys
from pathlib import Path

from . import resource_directory

GRAPHS = {"receiver": "lora_rx.grc", "gateway": "gateway_rx.grc"}


def companion_environment(recording=None):
    env = os.environ.copy()
    block_path = str(resource_directory() / "blocks")
    env["GRC_BLOCKS_PATH"] = os.pathsep.join(filter(None, (block_path, env.get("GRC_BLOCKS_PATH"))))
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    if recording is not None:
        env["LORAWAN_GRC_RECORDING"] = str(Path(recording).resolve())
    return env


def main(argv=None):
    parser = argparse.ArgumentParser(description="Open the working receiver in GNU Radio Companion")
    parser.add_argument("--graph", choices=GRAPHS, default="gateway")
    parser.add_argument(
        "--workspace",
        type=Path,
        default=Path("results/companion"),
        help="Generated Python (default: results/companion)",
    )
    parser.add_argument("--gtk", action="store_true", help="Use the GTK editor instead of the Qt editor")
    args = parser.parse_args(argv)
    executable = Path(sys.executable).parent / "gnuradio-companion"
    if not executable.is_file():
        parser.error("GNU Radio Companion is not installed; use development/environment.yml")
    working_copy = resource_directory() / "hier" / GRAPHS[args.graph]
    environment = companion_environment()
    generated_directory = (args.workspace / "generated").resolve()
    generated_directory.mkdir(parents=True, exist_ok=True)
    environment["GRC_HIER_PATH"] = str(generated_directory)
    # Use this environment's Python; the upstream script has an /usr/bin/env shebang.
    raise SystemExit(
        subprocess.call(
            [sys.executable, str(executable), "--gtk" if args.gtk else "--qt", str(working_copy)],
            env=environment,
        )
    )


if __name__ == "__main__":
    main()
