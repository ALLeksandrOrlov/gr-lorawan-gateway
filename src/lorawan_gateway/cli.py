"""Command-line entry point; importing/help never loads GNU Radio or SDR drivers."""

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from .backends.base import BackendError
from .config import LabConfig, load_config


def simulation_arguments(parser):
    parser.add_argument("--config", type=Path)
    parser.add_argument("--noise-voltage", type=float)
    parser.add_argument("--frequency-offset-hz", type=float)
    parser.add_argument("--seed", type=int)
    parser.add_argument("--output", type=Path, default=Path("results/abc.json"))


def simulate(args):
    from .lab.simulation import run_demo

    values = asdict(load_config(args.config).lab if args.config else LabConfig())
    for key in values:
        if (value := getattr(args, key)) is not None:
            values[key] = value
    config = LabConfig(**values)
    result = run_demo(**asdict(config))
    write_json(args.output, result)
    print(f"PASS: A/RX1/RX2, B/beacon/ping, C/continuous RX; {result['gateway_uplinks']} uplinks")
    print(f"Report: {args.output.resolve()}")


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description="GNU Radio LoRaWAN gateway laboratory")
    sub = parser.add_subparsers(dest="command", required=True)
    simulation_arguments(sub.add_parser("simulate", help="Run the A/B/C IQ laboratory"))
    sub.add_parser("backends", help="List IQ sources without opening hardware")
    devices = sub.add_parser("devices", help="Enumerate SoapySDR devices (receive side)")
    devices.add_argument("--driver")
    capture = sub.add_parser("capture", help="Record IQ using the selected source; RX only")
    capture.add_argument("--config", type=Path, required=True)
    capture.add_argument("--samples", type=int, default=8_000_000)
    capture.add_argument("--output", type=Path, required=True)
    decode = sub.add_parser("decode", help="Decode an IQ recording through the common receiver")
    decode.add_argument("recording", type=Path)
    decode.add_argument("--output", type=Path, default=Path("results/decoded.json"))
    args = parser.parse_args(argv)
    try:
        if args.command == "simulate":
            simulate(args)
        elif args.command == "backends":
            from .backends import available_sources

            print(json.dumps(available_sources(), indent=2))
        elif args.command == "devices":
            from .backends.soapy import enumerate_devices

            print(json.dumps(enumerate_devices({"driver": args.driver} if args.driver else {}), indent=2))
        elif args.command == "capture":
            from .backends import create_source

            if args.samples <= 0:
                raise ValueError("--samples must be positive")
            recording = create_source(load_config(args.config).sdr).capture(args.samples)
            recording.save(args.output)
            print(f"Saved {len(recording.samples)} IQ samples: {args.output.resolve()}")
        elif args.command == "decode":
            from .backends.iq import IQCapture
            from .phy import GNUradioPHY

            capture = IQCapture.load(args.recording)
            packets = GNUradioPHY().decode_capture(capture)
            write_json(
                args.output,
                {
                    "packets": [
                        {"payload": p.hex(), "frequency": r.frequency, "sf": r.sf} for p, r in packets
                    ],
                    "timing": "Packet RF timestamps are not yet available",
                },
            )
            print(f"Decoded {len(packets)} packets: {args.output.resolve()}")
    except (ValueError, OSError, BackendError, ImportError, TimeoutError) as exc:
        parser.exit(2, f"error: {exc}\n")


if __name__ == "__main__":
    main()
