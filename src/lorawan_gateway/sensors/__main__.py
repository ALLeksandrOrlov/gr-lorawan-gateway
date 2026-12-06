"""Run PC sensor applications and RadioLib over DongLoRa USB modems."""

import argparse
import json
import os
import signal
import threading
from dataclasses import replace
from pathlib import Path

from .config import load_config
from .fleet import preview
from .processes import run_sensors


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("configs/sensors.example.toml"))
    parser.add_argument("--device", help="Run only the named sensor")
    parser.add_argument(
        "--nonce-floor",
        type=int,
        default=os.environ.get("LWG_NONCE_FLOOR") or None,
        help="First-use DevNonce boundary; also LWG_NONCE_FLOOR",
    )
    parser.add_argument("--journal", type=Path, help="Supervisor JSONL journal")
    parser.add_argument(
        "--duration", type=float, help="Bound the run in seconds; otherwise continue until Ctrl+C"
    )
    parser.add_argument("--dry-run", action="store_true", help="Print model samples without opening USB")
    parser.add_argument(
        "--activation", choices=("resume", "join"), help="Override every node's activation mode"
    )
    parser.add_argument(
        "--port", action="append", default=[], metavar="NAME=PATH", help="Override a serial path"
    )
    parser.add_argument(
        "--quiet", action="store_true", help="Write events only to the journal, print final summary"
    )
    args = parser.parse_args(argv)
    try:
        ports = {}
        for value in args.port:
            name, separator, path = value.partition("=")
            if not separator or not name or not path or name in ports:
                raise ValueError("Each --port must contain a distinct NAME=PATH")
            ports[name] = path
        config = load_config(args.config, ports=ports, activation=args.activation)
        if args.device:
            devices = tuple(node for node in config.devices if node.name == args.device)
            if not devices:
                raise ValueError("Unknown sensor name")
            config = replace(
                config, devices=devices, journal=config.journal.with_name(f"fleet-{args.device}.jsonl")
            )
        if args.nonce_floor is not None:
            config = replace(
                config, devices=tuple(replace(node, nonce_floor=args.nonce_floor) for node in config.devices)
            )
        if args.journal:
            config = replace(config, journal=args.journal.resolve())
        if args.dry_run:
            print(json.dumps(preview(config), indent=2, ensure_ascii=False))
            return 0
        stop = threading.Event()
        previous = {number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM)}
        try:
            for number in previous:
                signal.signal(number, lambda _number, _frame: stop.set())
            summary = run_sensors(config, duration=args.duration, stop_event=stop, echo=not args.quiet)
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0 if summary["status"] == "completed" else 1
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"Sensor fleet: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
