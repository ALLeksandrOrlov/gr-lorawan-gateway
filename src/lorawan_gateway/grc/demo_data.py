"""Create a deterministic multichannel recording for the Companion file example."""

import argparse
from pathlib import Path

import numpy as np


def main(argv=None):
    from ..backends.iq import IQCapture
    from ..phy import WIDEBAND_CENTER, WIDEBAND_RATE, GNUradioPHY
    from ..radio import EU433_CHANNELS, RadioProfile

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("results/grc-demo.npz"))
    args = parser.parse_args(argv)
    phy = GNUradioPHY()
    signals = []
    for frequency, sf in zip(EU433_CHANNELS, (7, 9, 12), strict=True):
        profile = RadioProfile(frequency=frequency, sf=sf)
        payload = f"GRC SF{sf}".encode() + b"\x00\xff"
        signals.append(phy.wideband(phy.encode(payload, profile), frequency))
    combined = np.zeros(max(map(len, signals)), dtype=np.complex64)
    for signal in signals:
        combined[: len(signal)] += signal
    IQCapture(combined, WIDEBAND_RATE, WIDEBAND_CENTER).save(args.output)
    print(f"Saved three simultaneous LoRa PHY packets: {args.output.resolve()}")


if __name__ == "__main__":
    main()
