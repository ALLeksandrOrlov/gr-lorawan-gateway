"""Launch Companion with packaged block definitions; no global settings edits."""

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import resource_directory

EXAMPLES = {
    "channel": "lora_channel.grc",
    "file": "gateway_iq_file.grc",
    "receiver": "../hier/lora_rx.grc",
    "gateway": "../hier/gateway_rx.grc",
}


def companion_environment(recording=None):
    env = os.environ.copy()
    block_path = str(resource_directory() / "blocks")
    env["GRC_BLOCKS_PATH"] = os.pathsep.join(filter(None, (block_path, env.get("GRC_BLOCKS_PATH"))))
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    if recording is not None:
        env["LORAWAN_GRC_RECORDING"] = str(Path(recording).resolve())
    return env


def main(argv=None):
    parser = argparse.ArgumentParser(description="Open our radio blocks and examples in GNU Radio Companion")
    parser.add_argument("--example", choices=EXAMPLES, default="channel")
    parser.add_argument("--recording", type=Path, help="NPZ capture for the file example")
    parser.add_argument(
        "--workspace",
        type=Path,
        default=Path("results/companion"),
        help="Editable copies and generated Python (default: results/companion)",
    )
    parser.add_argument("--gtk", action="store_true", help="Use the GTK editor instead of the Qt editor")
    args = parser.parse_args(argv)
    executable = Path(sys.executable).parent / "gnuradio-companion"
    if not executable.is_file():
        parser.error(
            "GNU Radio Companion is not installed in this Python environment; see the environment setup in README.md"
        )
    recording = args.recording
    if args.example == "file":
        recording = recording or Path("results/grc-demo.npz")
        if not recording.is_file():
            parser.error("Recording not found. Run `make grc-demo-data` or pass --recording PATH")
    example = resource_directory() / "examples" / EXAMPLES[args.example]
    args.workspace.mkdir(parents=True, exist_ok=True)
    if args.example in {"receiver", "gateway"}:
        # Editing this hierarchy must change the source used by the gateway.
        working_copy = example.resolve()
    else:
        working_copy = (args.workspace / example.name).resolve()
        if not working_copy.exists():
            shutil.copyfile(example, working_copy)
    environment = companion_environment(recording)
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
