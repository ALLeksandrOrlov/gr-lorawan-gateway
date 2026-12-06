"""Application receipts and isolation among independently owned USB devices."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from io import StringIO

import pytest

from lorawan_gateway.sensors.codec import COMMAND_PORT, decode_telemetry, encode_interval_command
from lorawan_gateway.sensors.config import DeviceConfig, FleetConfig
from lorawan_gateway.sensors.endpoint import Downlink, UplinkResult
from lorawan_gateway.sensors.fleet import Journal, SensorWorker, run_fleet, state_ownership
from lorawan_gateway.sensors.state import SensorState


def configuration(tmp_path, count=1):
    nodes = tuple(
        DeviceConfig(f"node{index}", f"/dev/node{index}", f"{index:016x}", model="counter")
        for index in range(1, count + 1)
    )
    return FleetConfig(nodes, state_directory=tmp_path / "state", journal=tmp_path / "events.jsonl")


def test_console_record_is_written_with_its_newline_in_one_call(tmp_path, monkeypatch):
    class Console(StringIO):
        def __init__(self):
            super().__init__()
            self.writes = []

        def write(self, text):
            self.writes.append(text)
            return super().write(text)

    console = Console()
    monkeypatch.setattr("sys.stdout", console)
    journal = Journal(tmp_path / "events.jsonl", echo=True)
    try:
        journal.emit("sample")
    finally:
        journal.close()
    assert len(console.writes) == 1
    assert console.writes[0].endswith("\n")


class ApplicationEndpoint:
    def __init__(self, node, **_options):
        self.node = node
        self.payloads = []
        self.messages = []

    def transmit(self, payload):
        self.payloads.append(payload)
        if len(self.payloads) == 1:
            self.messages.append(Downlink(COMMAND_PORT, encode_interval_command(42, 120), 1, 3))
        return UplinkResult(len(self.payloads), 868.9, 5, 1)

    def take_downlinks(self):
        messages, self.messages = self.messages, []
        return messages


def test_command_received_over_radio_changes_application_and_next_uplink_receipt(tmp_path):
    config = configuration(tmp_path)
    journal = Journal(config.journal)
    try:
        worker = SensorWorker(
            config.devices[0],
            config,
            journal,
            threading.Event(),
            time.monotonic() + 10,
            endpoint_factory=ApplicationEndpoint,
        )
        worker.state = SensorState(config.devices[0], config.state_directory)
        worker.transmit()
        assert worker.state.interval_seconds == 120
        assert worker.commands_applied == 1
        worker.transmit()
        assert decode_telemetry(worker.endpoint.payloads[1])["applied_command_id"] == 42
    finally:
        journal.close()
    records = [json.loads(line) for line in config.journal.read_text().splitlines()]
    assert any(
        record["kind"] == "application_command" and record["status"] == "applied" for record in records
    )
    assert len([record for record in records if record["kind"] == "uplink_completed"]) == 2


def test_one_disconnected_board_does_not_prevent_other_boards_from_starting(tmp_path):
    config = configuration(tmp_path, 3)
    connected, closed = set(), set()

    class Endpoint:
        def __init__(self, node, **_options):
            self.name = node.name

        def connect(self):
            if self.name == "node1":
                raise OSError("USB removed")
            connected.add(self.name)
            return {"active": "1"}

        def close(self):
            closed.add(self.name)

    result = run_fleet(config, duration=0.03, endpoint_factory=Endpoint)
    assert result["status"] == "failed"
    assert [node["status"] for node in result["nodes"]] == ["failed", "completed", "completed"]
    assert connected == {"node2", "node3"}
    assert closed == {"node1", "node2", "node3"}
    assert all(node["transmitted"] == 0 for node in result["nodes"])


def test_second_process_cannot_own_same_application_state(tmp_path):
    with state_ownership(tmp_path):
        with pytest.raises(RuntimeError, match="Another"):
            with state_ownership(tmp_path):
                pytest.fail("Concurrent writer acquired the fleet state")


def test_continuous_service_stops_cleanly_and_journal_has_no_infinite_numbers(tmp_path):
    config = configuration(tmp_path)
    stop = threading.Event()
    closed = []

    class Endpoint:
        def __init__(self, node, **_options):
            self.name = node.name

        def connect(self):
            stop.set()
            return {"active": "1"}

        def close(self):
            closed.append(self.name)

    result = run_fleet(config, stop_event=stop, endpoint_factory=Endpoint)
    assert result["status"] == "completed" and result["stopped"]
    assert closed == ["node1"]
    journal = config.journal.read_text()
    assert "Infinity" not in journal
    assert json.loads(journal.splitlines()[0])["duration_seconds"] is None


def test_uncertain_uplink_stops_that_worker_without_reusing_sample(tmp_path):
    config = configuration(tmp_path)
    journal = Journal(config.journal)

    class Endpoint(ApplicationEndpoint):
        def transmit(self, payload):
            self.payloads.append(payload)
            raise TimeoutError("USB terminal response lost")

    try:
        worker = SensorWorker(
            config.devices[0],
            config,
            journal,
            threading.Event(),
            time.monotonic() + 10,
            endpoint_factory=Endpoint,
        )
        worker.state = SensorState(config.devices[0], config.state_directory)
        with pytest.raises(TimeoutError):
            worker.transmit()
        assert len(worker.endpoint.payloads) == 1
        restored = SensorState(config.devices[0], config.state_directory)
        assert decode_telemetry(restored.prepare_sample())["sequence"] == 1
    finally:
        journal.close()


@pytest.mark.parametrize("second_fails", [False, True])
def test_periodic_uplinks_wait_for_every_activation_attempt(tmp_path, monkeypatch, second_fails):
    config = configuration(tmp_path, 2)
    stop = threading.Event()
    first_ready = threading.Event()
    second_waiting = threading.Event()
    finish_second = threading.Event()
    first_transmitted = threading.Event()
    second_finished = threading.Event()
    # No radio or clock calibration is under test: skip the real 30-second
    # quiet period, then exercise the public runner with a delayed peer.
    monkeypatch.setattr(SensorWorker, "wait_until", lambda self, _target, **_kwargs: self.running())

    class Endpoint(ApplicationEndpoint):
        def connect(self):
            return {"active": "0"}

        def activate(self):
            if self.node.name == "node1":
                first_ready.set()
            else:
                second_waiting.set()
                assert finish_second.wait(1)
                second_finished.set()
                if second_fails:
                    raise OSError("Second endpoint failed during activation")
            return {"active": "1"}

        def transmit(self, _payload):
            assert second_finished.is_set(), "Periodic telemetry overlapped another device's activation"
            if self.node.name == "node1":
                first_transmitted.set()
            return UplinkResult(1, 868.9, 5, 0)

        def poll(self, seconds):
            time.sleep(min(seconds, 0.005))

        def close(self):
            pass

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run_fleet, config, duration=2, stop_event=stop, endpoint_factory=Endpoint)
        try:
            assert first_ready.wait(1) and second_waiting.wait(1)
            assert not first_transmitted.wait(0.03)
            finish_second.set()
            assert first_transmitted.wait(1)
        finally:
            finish_second.set()
            stop.set()
        result = future.result(timeout=2)
    assert result["nodes"][0]["transmitted"] == 1
    assert result["nodes"][1]["status"] == ("failed" if second_fails else "completed")
