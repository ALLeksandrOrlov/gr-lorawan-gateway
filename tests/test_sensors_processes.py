"""The primary launcher must isolate RadioLib nodes across OS processes."""

import multiprocessing
import time

from lorawan_gateway.sensors.__main__ import main
from lorawan_gateway.sensors.config import DeviceConfig, FleetConfig
from lorawan_gateway.sensors.processes import StartupGate, run_sensors


def test_process_gate_releases_once_after_every_device_arrives():
    gate = StartupGate(multiprocessing.get_context("spawn"), ("one", "two"))
    gate.arrive("one")
    gate.arrive("one")
    assert gate.released_at is None
    last_activation = time.monotonic()
    gate.arrive("two")
    released = gate.released_at
    assert released >= last_activation + 1
    gate.arrive("two")
    assert gate.released_at == released


def test_two_missing_modems_fail_independently_through_the_primary_runner(tmp_path):
    devices = tuple(
        DeviceConfig(f"node{index}", f"/dev/lwg-absent-{index}", f"{index:016x}", nonce_floor=0)
        for index in (1, 2)
    )
    config = FleetConfig(devices, state_directory=tmp_path / "state", journal=tmp_path / "events.jsonl")
    result = run_sensors(config, duration=1)
    assert result["status"] == "failed"
    assert len(result["nodes"]) == 2
    assert all(node["status"] == "failed" for node in result["nodes"])
    assert (config.state_directory / "node1" / "0000000000000001.mac.json").exists()
    assert (config.state_directory / "node2" / "0000000000000002.mac.json").exists()


def test_primary_cli_dry_run_uses_donglora_config_without_state_writes(tmp_path, capsys):
    path = tmp_path / "sensors.toml"
    path.write_text('[[devices]]\nname="one"\nport="/dev/unused"\ndev_eui="0000000000000001"\n')
    assert main(["--config", str(path), "--dry-run"]) == 0
    assert '"hardware_opened": false' in capsys.readouterr().out
    assert not (tmp_path.parent / "results").exists()
