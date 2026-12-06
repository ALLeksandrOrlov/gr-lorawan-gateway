"""Validate packet and radio parameters before they reach the live pipeline."""

import pytest

from lorawan_gateway.radio import RadioProfile, ReceivedPacket, Transmission


@pytest.mark.parametrize(
    "settings",
    [
        {"frequency": float("nan")},
        {"frequency": float("inf")},
        {"frequency": True},
        {"frequency": 433_175_000.5},
        {"sf": 7.5},
        {"sf": True},
        {"bandwidth": 125_000.0},
        {"sample_rate": 500_000.0},
        {"downlink": 1},
    ],
)
def test_invalid_radio_profiles_cannot_enter_native_dsp(settings):
    with pytest.raises(ValueError):
        RadioProfile(**settings)


@pytest.mark.parametrize("packet_type", [Transmission, ReceivedPacket])
@pytest.mark.parametrize("timestamp", [float("nan"), float("inf"), -1, True, "1"])
def test_invalid_packet_times_cannot_enter_radio_queues(packet_type, timestamp):
    with pytest.raises(ValueError, match="timestamp"):
        packet_type(b"radio", RadioProfile(), timestamp)


@pytest.mark.parametrize("packet_type", [Transmission, ReceivedPacket])
@pytest.mark.parametrize("payload", [b"", bytes(256), "radio", bytearray(b"radio")])
def test_radio_payload_contract_is_checked_at_construction(packet_type, payload):
    with pytest.raises(ValueError, match="payload"):
        packet_type(payload, RadioProfile(), 1.0)
