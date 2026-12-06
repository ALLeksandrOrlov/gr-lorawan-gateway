"""Receive two independent SX1262 packets sharing one frequency at different SFs."""

import hashlib
import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.radio


def test_recorded_same_channel_packets_match_the_live_receiver():
    pytest.importorskip("gnuradio")
    from lorawan_gateway.backends.iq import IQCapture
    from lorawan_gateway.phy import GNUradioPHY

    folder = Path(__file__).parent / "fixtures" / "heltec-v3-sx1262-same-channel-multisf"
    provenance = json.loads((folder / "provenance.json").read_text())
    path = folder / "uplinks.npz"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == provenance["fixture_sha256"]
    capture = IQCapture.load(path)
    assert hashlib.sha256(capture.samples.tobytes()).hexdigest() == provenance["sample_bytes_sha256"]
    frames = GNUradioPHY().decode_capture(
        capture, frequencies=(868_900_000,), spreading_factors=range(7, 13), with_timing=True
    )
    expected = {(p["frequency"], p["sf"], p["payload_hex"]) for p in provenance["expected_packets"]}
    assert len(frames) == 2
    assert {(f.profile.frequency, f.profile.sf, f.payload.hex()) for f in frames} == expected
    original = {f["sf"]: f for f in provenance["live_frames_original_sample_clock"]}
    crop_start = provenance["crop_start_sample"]
    for frame in frames:
        margin = 2**frame.profile.sf / frame.profile.bandwidth * capture.sample_rate
        assert 0 <= frame.start_sample < frame.end_sample <= len(capture.samples)
        assert frame.start_sample + crop_start == pytest.approx(
            original[frame.profile.sf]["start_sample"], abs=margin
        )
        assert frame.end_sample + crop_start == pytest.approx(
            original[frame.profile.sf]["end_sample"], abs=margin
        )
        assert frame.end_sample - frame.start_sample == pytest.approx(
            frame.profile.airtime(len(frame.payload)) * capture.sample_rate, abs=margin
        )
    overlap = min(f.end_sample for f in frames) - max(f.start_sample for f in frames)
    assert overlap > 2**8 / 125_000 * capture.sample_rate
