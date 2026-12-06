"""Decode overlapping packets from two physical SX1262 transmitters."""

import hashlib
import json
from collections import Counter
from pathlib import Path

import pytest

pytestmark = pytest.mark.radio


def test_independent_two_channel_recording_retains_both_packets_and_overlap():
    pytest.importorskip("gnuradio")
    from lorawan_gateway.backends.iq import IQCapture
    from lorawan_gateway.phy import GNUradioPHY
    from lorawan_gateway.radio import RadioProfile

    folder = Path(__file__).parent / "fixtures" / "heltec-v3-sx1262-two-channel-sf7"
    provenance = json.loads((folder / "provenance.json").read_text())
    path = folder / provenance["fixture"]["path"]
    assert hashlib.sha256(path.read_bytes()).hexdigest() == provenance["fixture"]["sha256"]
    capture = IQCapture.load(path)
    assert len(capture.samples) == provenance["crop"]["sample_count"] == 1_200_000
    assert hashlib.sha256(capture.samples.tobytes()).hexdigest() == provenance["crop"]["sample_bytes_sha256"]
    assert capture.sample_rate == 8_000_000 and capture.center_frequency == 869_000_000
    assert capture.start_time_ns is None

    # Expected bytes were passed to the two boards before capturing RF. The
    # fixture contains their emitted IQ; this test never calls our transmitter.
    expected = [
        (bytes.fromhex(packet["payload_hex"]), RadioProfile(frequency=packet["frequency"], sf=packet["sf"]))
        for packet in provenance["expected_packets"]
    ]
    assert len(expected) == 2 and all(len(payload) == 64 for payload, _ in expected)
    assert {profile.frequency for _, profile in expected} == {868_900_000, 869_100_000}
    frames = GNUradioPHY().decode_capture(
        capture, frequencies=(868_900_000, 869_100_000), spreading_factors=range(7, 13), with_timing=True
    )
    assert Counter((frame.payload, frame.profile) for frame in frames) == Counter(expected)

    # Baseline positions use the same synchronizer on the full recording.
    # Their tolerance detects regressions; it does not calibrate RF timestamps.
    baselines = {frame["frequency"]: frame for frame in provenance["timing_observations"]["frames_in_crop"]}
    for frame in frames:
        assert frame.sample_rate == capture.sample_rate
        assert 0 <= frame.start_sample < frame.end_sample <= len(capture.samples)
        symbol_samples = 2**frame.profile.sf / frame.profile.bandwidth * capture.sample_rate
        tolerance = provenance["timing_observations"]["baseline_tolerance_symbols"] * symbol_samples
        baseline = baselines[frame.profile.frequency]
        assert abs(frame.start_sample - baseline["start_sample"]) <= tolerance
        assert abs(frame.end_sample - baseline["end_sample"]) <= tolerance
        duration = frame.end_sample - frame.start_sample
        assert abs(duration - frame.profile.airtime(len(frame.payload)) * capture.sample_rate) <= tolerance
    overlap = min(frame.end_sample for frame in frames) - max(frame.start_sample for frame in frames)
    assert overlap > 2**7 / 125_000 * capture.sample_rate
