"""Decode a packet emitted by SX1262/RadioLib, not by this GNU Radio transmitter."""

import hashlib
import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.radio


def test_independent_heltec_sx1262_recording_decodes_declared_payload():
    pytest.importorskip("gnuradio")
    from lorawan_gateway.backends.iq import IQCapture
    from lorawan_gateway.phy import GNUradioPHY
    from lorawan_gateway.radio import RadioProfile

    folder = Path(__file__).parent / "fixtures" / "heltec-v3-sx1262-sf7"
    provenance = json.loads((folder / "provenance.json").read_text())
    path = folder / provenance["fixture"]["path"]
    assert hashlib.sha256(path.read_bytes()).hexdigest() == provenance["fixture"]["sha256"]
    capture = IQCapture.load(path)
    assert len(capture.samples) == provenance["crop"]["sample_count"] == 544_000
    assert capture.sample_rate == 8_000_000 and capture.center_frequency == 869_000_000
    assert capture.start_time_ns is None
    expected = bytes.fromhex(provenance["expected_payload_hex"])
    assert expected == b"PHY-independent\x00\xff"
    profile = RadioProfile(frequency=868_900_000, sf=7)
    decoded = GNUradioPHY().decode_capture(
        capture, frequencies=(868_900_000, 869_100_000), spreading_factors=range(7, 13)
    )
    assert decoded == [(expected, profile)]
