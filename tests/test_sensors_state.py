"""Restart-safe sample identities and idempotent application commands."""

import json

import pytest

from lorawan_gateway.sensors.codec import COMMAND_PORT, decode_telemetry, encode_interval_command
from lorawan_gateway.sensors.config import DeviceConfig
from lorawan_gateway.sensors.state import SensorState


def node(**options):
    return DeviceConfig("meter", "/dev/test", "0000000000000001", model="counter", **options)


def test_generated_sample_identity_is_reserved_before_an_uncertain_radio_result(tmp_path):
    state = SensorState(node(), tmp_path)
    first = decode_telemetry(state.prepare_sample())
    restarted = SensorState(node(), tmp_path)
    second = decode_telemetry(restarted.prepare_sample())
    assert (first["sequence"], second["sequence"]) == (0, 1)
    assert (first["value"], second["value"]) == (0, 1)


def test_interval_application_is_persistent_and_acknowledged_in_next_observation(tmp_path):
    state = SensorState(node(), tmp_path)
    command = encode_interval_command(42, 120)
    assert state.apply_downlink(COMMAND_PORT, command)["status"] == "applied"
    assert state.apply_downlink(COMMAND_PORT, command)["status"] == "duplicate"
    restarted = SensorState(node(), tmp_path)
    assert restarted.interval_seconds == 120
    assert decode_telemetry(restarted.prepare_sample())["applied_command_id"] == 42
    assert restarted.apply_downlink(COMMAND_PORT, encode_interval_command(41, 60))["status"] == "stale"
    assert restarted.interval_seconds == 120


def test_reused_identifier_with_different_command_does_not_apply(tmp_path):
    state = SensorState(node(), tmp_path)
    state.apply_downlink(COMMAND_PORT, encode_interval_command(42, 120))
    with pytest.raises(ValueError, match="different"):
        state.apply_downlink(COMMAND_PORT, encode_interval_command(42, 30))
    assert state.interval_seconds == 120


def test_unknown_port_does_not_change_state(tmp_path):
    state = SensorState(node(), tmp_path)
    assert state.apply_downlink(99, b"not a command")["status"] == "ignored_port"
    assert state.interval_seconds == 60


def test_corrupt_state_is_not_silently_reset(tmp_path):
    state = SensorState(node(), tmp_path)
    state.prepare_sample()
    state.path.write_text(json.dumps({"version": 1, "dev_eui": "0000000000000002"}))
    with pytest.raises(ValueError):
        SensorState(node(), tmp_path)
