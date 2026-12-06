"""Verify real GNU Radio IQ processing without opening a USB or radio device."""

import json

from gnuradio import gr

from lorawan_gateway.phy import GNUradioPHY
from lorawan_gateway.radio import RadioProfile


def main():
    phy = GNUradioPHY()
    checked = []
    for sf in (7, 8):
        payload = b"container-phy-check" + bytes((sf,))
        profile = RadioProfile(frequency=868_900_000, sf=sf)
        iq = phy.encode(payload, profile)
        if phy.decode(iq, profile) != [payload]:
            raise RuntimeError(f"SF{sf} LoRa encode/decode did not preserve bytes")
        wideband = phy.wideband(iq, profile.frequency, center_frequency=869_000_000)
        frames = phy.decode_gateway(
            wideband,
            frequencies=(868_900_000, 869_100_000),
            spreading_factors=(7, 8),
            center_frequency=869_000_000,
            with_timing=True,
        )
        if len(frames) != 1 or frames[0].payload != payload:
            raise RuntimeError(f"SF{sf} receiver bank did not preserve the frame")
        if frames[0].start_sample is None or frames[0].end_sample <= frames[0].start_sample:
            raise RuntimeError("Patched sample-boundary metadata is unavailable")
        checked.append({"sf": sf, "bytes": len(payload), "iq_samples": len(iq)})
    print(json.dumps({"status": "passed", "gnuradio": gr.version(), "checks": checked}))


if __name__ == "__main__":
    main()
