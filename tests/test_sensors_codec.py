"""Application wire examples shared by simulated sensors and MQTT consumers."""

import pytest

from lorawan_gateway.sensors.codec import (
    decode_command,
    decode_telemetry,
    encode_interval_command,
    encode_telemetry,
)


def test_temperature_wire_example_and_application_receipt():
    wire = bytes.fromhex("010100000001000009290000002a")
    decoded = decode_telemetry(wire)
    assert decoded == {
        "version": 1,
        "model": "temperature",
        "sequence": 1,
        "value_raw": 2345,
        "value": 23.45,
        "unit": "°C",
        "applied_command_id": 42,
    }
    assert encode_telemetry("temperature", 1, 2345, 42) == wire


def test_interval_command_wire_example():
    wire = bytes.fromhex("01010000002a0000003c")
    assert encode_interval_command(42, 60) == wire
    assert decode_command(wire) == {
        "version": 1,
        "command": "set_interval",
        "command_id": 42,
        "interval_seconds": 60,
    }


@pytest.mark.parametrize(
    "wire",
    [
        b"",
        b"\x01" * 9,
        bytes.fromhex("02010000002a0000003c"),
        bytes.fromhex("01020000002a0000003c"),
        bytes.fromhex("0101000000000000003c"),
        bytes.fromhex("01010000002a00000001"),
    ],
)
def test_invalid_commands_are_rejected_before_model_state_changes(wire):
    with pytest.raises(ValueError):
        decode_command(wire)


@pytest.mark.parametrize("model,value", [("contact", 2), ("counter", -1), ("absent", 0)])
def test_model_values_are_validated_on_both_wire_boundaries(model, value):
    with pytest.raises(ValueError):
        encode_telemetry(model, 0, value)


@pytest.mark.parametrize("value", [True, 1.5, -1, 2**32])
def test_identifiers_are_bounded_integers(value):
    with pytest.raises(ValueError):
        encode_interval_command(value, 60)
