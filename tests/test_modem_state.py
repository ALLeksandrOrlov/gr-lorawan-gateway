"""Crash boundaries must preserve nonces, counters and RF quiet time."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from lorawan_gateway.modem.endpoint import RadioLibEndpoint
from lorawan_gateway.modem.radiolib import DOWNLINK_MALFORMED
from lorawan_gateway.sensors.config import DeviceConfig


def config(activation="join"):
    return DeviceConfig("temperature", "/unused", "0000000000000001", activation=activation)


def test_join_reserves_nonce_before_the_native_stack_can_transmit(tmp_path):
    endpoint = RadioLibEndpoint(config(), state_directory=tmp_path, nonce_floor=100)

    def interrupted_join(nonce):
        persisted = json.loads(endpoint.path.read_text())
        assert nonce == 100
        assert persisted["nonce_floor"] == 101
        assert persisted["dirty"] is True
        raise TimeoutError("USB lost")

    endpoint.node = SimpleNamespace(join=interrupted_join, save=lambda: (b"nonces", b"session"))
    with pytest.raises(TimeoutError):
        endpoint.activate()
    persisted = json.loads(endpoint.path.read_text())
    assert persisted["nonce_floor"] == 101
    assert persisted["dirty"] is True
    assert endpoint.path.stat().st_mode & 0o777 == 0o600


def test_interrupted_session_requires_an_explicit_join(tmp_path):
    RadioLibEndpoint(config(), state_directory=tmp_path, nonce_floor=100)
    endpoint = RadioLibEndpoint(config("resume"), state_directory=tmp_path)
    with pytest.raises(RuntimeError, match="clean host session"):
        endpoint.activate()


def test_rejected_downlink_preserves_completed_uplink_and_clean_session(tmp_path):
    endpoint = RadioLibEndpoint(config(), state_directory=tmp_path, nonce_floor=100)
    records = []
    endpoint.record_sink = lambda record: records.append(json.loads(record))
    exchange = SimpleNamespace(counter=7, frequency=868.9, datarate=5)
    endpoint.node = SimpleNamespace(
        wait_seconds=0,
        transmit=lambda *_: (DOWNLINK_MALFORMED, exchange),
        save=lambda: (b"nonces", b"advanced-session"),
    )
    result = endpoint.transmit(b"sample")
    assert result.counter == 7
    assert result.receive_window == 0
    assert endpoint.take_downlinks() == []
    saved = json.loads(endpoint.path.read_text())
    assert saved["dirty"] is False
    assert bytes.fromhex(saved["session"]) == b"advanced-session"
    assert records[0]["event"] == "downlink_rejected"


def test_usb_failure_keeps_session_dirty(tmp_path):
    endpoint = RadioLibEndpoint(config(), state_directory=tmp_path, nonce_floor=100)

    def disconnected(*_):
        raise RuntimeError("USB disconnected")

    endpoint.node = SimpleNamespace(
        wait_seconds=0, transmit=disconnected, save=lambda: (b"nonces", b"session")
    )
    with pytest.raises(RuntimeError, match="USB disconnected"):
        endpoint.transmit(b"sample")
    assert json.loads(endpoint.path.read_text())["dirty"] is True


def test_first_use_boundary_cannot_replace_existing_host_state(tmp_path):
    RadioLibEndpoint(config(), state_directory=tmp_path, nonce_floor=100)
    endpoint = RadioLibEndpoint(config(), state_directory=tmp_path, nonce_floor=0)
    assert endpoint.state["nonce_floor"] == 100
    with pytest.raises(ValueError, match="lower DevNonce"):
        RadioLibEndpoint(config(), state_directory=tmp_path, nonce_floor=200)


@pytest.mark.parametrize("field,value", [("nonce_floor", True), ("dirty", "false"), ("quiet_until", -1)])
def test_damaged_state_is_rejected_before_usb_access(tmp_path, field, value):
    endpoint = RadioLibEndpoint(config(), state_directory=tmp_path, nonce_floor=100)
    saved = json.loads(endpoint.path.read_text())
    saved[field] = value
    endpoint.path.write_text(json.dumps(saved))
    with pytest.raises(ValueError, match="Invalid saved"):
        RadioLibEndpoint(config(), state_directory=tmp_path)


def test_custom_identity_reuses_the_server_registration_file(tmp_path):
    credentials = tmp_path / "devices.private.toml"
    credentials.write_text(
        '[[devices]]\nname="third"\ndev_eui="0000000000000003"\n'
        'join_eui="0102030405060708"\napp_key="' + "ab" * 16 + '"\n'
    )
    node = replace(config(), dev_eui="0000000000000003", credentials_file=str(credentials))
    endpoint = RadioLibEndpoint(node, state_directory=tmp_path / "state", nonce_floor=0)
    assert endpoint.credentials.app_key == "ab" * 16
    assert "abab" not in repr(endpoint.credentials)
