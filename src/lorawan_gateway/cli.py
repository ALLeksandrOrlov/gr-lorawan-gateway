"""Command-line entry point; importing/help never loads GNU Radio or SDR drivers."""

import argparse
import json
from pathlib import Path

from .backends.base import BackendError
from .config import load_config


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description="GNU Radio LoRaWAN capture tools")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("backends", help="List IQ sources without opening hardware")
    devices = sub.add_parser("devices", help="Enumerate SoapySDR devices (receive side)")
    devices.add_argument("--driver")
    capture = sub.add_parser("capture", help="Record IQ using the selected source; RX only")
    capture.add_argument("--config", type=Path, required=True)
    capture.add_argument("--samples", type=int, default=8_000_000)
    capture.add_argument("--output", type=Path, required=True)
    decode = sub.add_parser("decode", help="Decode an IQ recording through the common receiver")
    decode.add_argument("recording", type=Path)
    decode.add_argument("--region", choices=("EU433", "RU864"), default="EU433")
    decode.add_argument("--sf", type=int, nargs="+", choices=range(7, 13), default=list(range(7, 13)))
    decode.add_argument("--sample-timing", action="store_true", help="Include estimated RF sample boundaries")
    decode.add_argument("--output", type=Path, default=Path("results/decoded.json"))
    args = parser.parse_args(argv)
    try:
        if args.command == "backends":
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
            from .radio import EU433, RU864

            capture = IQCapture.load(args.recording)
            plan = {"EU433": EU433, "RU864": RU864}[args.region]
            packets = GNUradioPHY().decode_capture(
                capture,
                frequencies=plan.uplink_channels,
                spreading_factors=args.sf,
                with_timing=args.sample_timing,
            )
            if args.sample_timing:
                records = [
                    {
                        "payload": p.payload.hex(),
                        "frequency": p.profile.frequency,
                        "sf": p.profile.sf,
                        "start_sample": p.start_sample,
                        "end_sample": p.end_sample,
                        "sample_rate": p.sample_rate,
                    }
                    for p in packets
                ]
            else:
                records = [{"payload": p.hex(), "frequency": r.frequency, "sf": r.sf} for p, r in packets]
            write_json(
                args.output,
                {
                    "packets": records,
                    "region": plan.name,
                    "timing": "RF sample-boundary estimates; no host/UTC time anchor"
                    if args.sample_timing
                    else "Sample timing not requested",
                },
            )
            print(f"Decoded {len(packets)} packets: {args.output.resolve()}")
    except (ValueError, OSError, BackendError, ImportError, TimeoutError) as exc:
        parser.exit(2, f"error: {exc}\n")


if __name__ == "__main__":
    main()
