"""Decode a sample interval from a gateway --record-iq capture."""

import argparse
import json
from pathlib import Path

import numpy as np

from lorawan_gateway.backends.iq import IQCapture
from lorawan_gateway.phy import GNUradioPHY


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("metadata", type=Path, help="epoch-XXXX.json")
    parser.add_argument("--start", type=int, required=True, help="First complex sample, zero-based")
    parser.add_argument("--count", type=int, required=True, help="Number of complex samples")
    args = parser.parse_args()
    metadata = json.loads(args.metadata.read_text())
    if metadata.get("format") != "ci8" or not metadata.get("complete"):
        parser.error("Expected a complete ci8 recording")
    if args.start < 0 or args.count <= 0 or args.start + args.count > metadata["samples"]:
        parser.error("Requested interval is outside the recording")
    if args.count > metadata["sample_rate"] * 2:
        parser.error("Replay at most two seconds per interval to bound memory use")
    path = args.metadata.with_suffix(".ci8")
    if path.stat().st_size != metadata["samples"] * 2:
        parser.error("Recording size does not match metadata")
    data = np.memmap(path, dtype=np.int8, mode="r")
    values = data[args.start * 2 : (args.start + args.count) * 2].astype(np.float32)
    samples = values.view(np.complex64) * np.float32(1 / metadata["scale"])
    capture = IQCapture(samples, metadata["sample_rate"], metadata["center_frequency"])
    packets = GNUradioPHY().decode_capture(
        capture, frequencies=(868900000, 869100000), spreading_factors=range(7, 13)
    )
    print(
        json.dumps(
            [
                dict(payload_hex=payload.hex(), frequency=profile.frequency, sf=profile.sf)
                for payload, profile in packets
            ]
        )
    )


if __name__ == "__main__":
    main()
