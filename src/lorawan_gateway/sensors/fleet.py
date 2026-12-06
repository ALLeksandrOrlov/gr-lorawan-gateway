"""Independent sensor workers with one serial owner and state writer per node."""

import fcntl
import json
import math
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .codec import decode_telemetry, encode_telemetry
from .endpoint import DeferredTransmission
from .models import create_model
from .state import SensorState


class Journal:
    """Append events immediately; long experiments do not accumulate RAM logs."""

    def __init__(self, path, *, echo=False):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.stream = path.open("a", buffering=1)
        self.lock = threading.Lock()
        self.echo = echo

    def emit(self, kind, node=None, **values):
        event = {
            "kind": kind,
            "time": datetime.now(timezone.utc).isoformat(),
            "monotonic_seconds": time.monotonic(),
            **values,
        }
        if node is not None:
            event.update(node=node.name, dev_eui=node.dev_eui)
        line = json.dumps(event, ensure_ascii=False, allow_nan=False)
        with self.lock:
            self.stream.write(line + "\n")
            if self.echo:
                # One write keeps short JSON records intact when independent
                # sensor processes share the container's stdout pipe.
                sys.stdout.write(line + "\n")
                sys.stdout.flush()

    def close(self):
        self.stream.close()


@contextmanager
def state_ownership(directory):
    """A second fleet must not reuse application identities while the first runs."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".fleet.lock").open("a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another sensor fleet owns this state directory") from exc
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


class StartupCoordinator:
    """Finish all activation attempts before periodic traffic can use the radio.

    A half-duplex gateway cannot hear another node's JoinRequest while sending
    a telemetry downlink. Failed nodes also arrive here so their peers can run.
    """

    def __init__(self, names):
        self.pending = set(names)
        self.lock = threading.Lock()
        self._released_at = None

    def arrive(self, name):
        with self.lock:
            self.pending.discard(name)
            if not self.pending and self._released_at is None:
                self._released_at = time.monotonic()

    @property
    def released_at(self):
        with self.lock:
            return self._released_at


class SensorWorker:
    """One device's application, serial protocol and schedule share one thread."""

    def __init__(self, node, fleet, journal, stop, deadline, *, endpoint_factory, startup=None):
        self.node = node
        self.fleet = fleet
        self.journal = journal
        self.stop = stop
        self.deadline = deadline
        self.startup = startup or StartupCoordinator([node.name])
        self.endpoint = endpoint_factory(
            node,
            timeout=fleet.command_timeout_seconds,
            record_sink=lambda record: self.emit("board_record", record=record),
        )
        self.state = None
        self.last_started = None
        self.next_due = None
        self.transmitted = 0
        self.commands_applied = 0
        self.pending_payload = None

    def emit(self, kind, **values):
        self.journal.emit(kind, self.node, **values)

    def running(self):
        return not self.stop.is_set() and time.monotonic() < self.deadline

    def wait_until(self, target, *, poll=False):
        while self.running() and time.monotonic() < target:
            remaining = min(target, self.deadline) - time.monotonic()
            if remaining <= 0:
                break
            if poll:
                self.endpoint.poll(min(0.1, remaining))
                self.consume_downlinks()
            else:
                self.stop.wait(min(0.1, remaining))
        return self.running()

    def consume_downlinks(self):
        for downlink in self.endpoint.take_downlinks():
            self.emit(
                "downlink_received",
                port=downlink.port,
                payload_hex=downlink.payload.hex(),
                window=downlink.window,
                counter=downlink.counter,
            )
            try:
                outcome = self.state.apply_downlink(downlink.port, downlink.payload)
            except ValueError as exc:
                self.emit("application_command_rejected", reason=str(exc))
                continue
            self.emit("application_command", **outcome)
            if outcome["status"] == "applied":
                self.commands_applied += 1
                if self.last_started is not None:
                    self.next_due = max(time.monotonic(), self.last_started + self.state.interval_seconds)

    def activate(self):
        while self.running():
            try:
                status = self.endpoint.activate()
                self.emit(
                    "session_ready",
                    activation=self.node.activation,
                    device_class=self.node.device_class,
                    status=status,
                )
                return True
            except DeferredTransmission as exc:
                self.emit("activation_deferred", seconds=exc.seconds)
                if not self.wait_until(time.monotonic() + exc.seconds):
                    return False
        return False

    def await_fleet_activation(self):
        """Poll endpoint health while peers complete their activation attempts."""
        self.startup.arrive(self.node.name)
        self.emit("activation_finished_waiting_for_peers")
        while self.running():
            released_at = self.startup.released_at
            if released_at is not None:
                self.next_due = released_at + self.node.phase_seconds
                self.emit(
                    "telemetry_schedule_ready",
                    released_at_monotonic_seconds=released_at,
                    first_due_monotonic_seconds=self.next_due,
                )
                return True
            self.endpoint.poll(min(0.1, max(0, self.deadline - time.monotonic())))
            self.consume_downlinks()
        return False

    def transmit(self):
        if self.pending_payload is None:
            self.pending_payload = self.state.prepare_sample()
            self.emit(
                "sample_prepared",
                payload_hex=self.pending_payload.hex(),
                telemetry=decode_telemetry(self.pending_payload),
            )
        started = time.monotonic()
        try:
            observation = self.endpoint.transmit(self.pending_payload)
        except DeferredTransmission as exc:
            self.emit("uplink_deferred", seconds=exc.seconds)
            self.next_due = started + exc.seconds
            return
        self.last_started = started
        self.next_due = started + self.state.interval_seconds
        self.transmitted += 1
        self.emit(
            "uplink_completed",
            telemetry=decode_telemetry(self.pending_payload),
            counter=observation.counter,
            frequency_mhz=observation.frequency_mhz,
            datarate=observation.datarate,
            receive_window=observation.receive_window,
            host_exchange_seconds=time.monotonic() - started,
            delivery="radio_launched_server_reception_not_yet_known",
        )
        self.pending_payload = None
        self.consume_downlinks()

    def run(self):
        result = {"name": self.node.name, "dev_eui": self.node.dev_eui, "status": "completed"}
        try:
            self.state = SensorState(self.node, self.fleet.state_directory)
            status = self.endpoint.connect()
            self.emit("endpoint_ready", port=self.node.port, status=status)
            # A fresh USB open can reboot the MCU and erase its RAM-only quiet
            # timer. The host therefore observes its own initial quiet period.
            ready = time.monotonic() + self.fleet.initial_quiet_seconds + self.node.phase_seconds
            if self.wait_until(ready) and self.activate() and self.await_fleet_activation():
                while self.running():
                    if time.monotonic() >= self.next_due:
                        self.transmit()
                    else:
                        remaining = self.next_due - time.monotonic()
                        if remaining > 0:
                            self.endpoint.poll(min(0.1, remaining))
                        self.consume_downlinks()
        except Exception as exc:
            result.update(status="failed", error=str(exc), error_type=type(exc).__name__)
            self.emit(
                "node_failed",
                error=str(exc),
                error_type=type(exc).__name__,
                uncertain_sample=None if self.pending_payload is None else self.pending_payload.hex(),
            )
        finally:
            # Arrival is idempotent. Failure before or during activation must
            # release healthy peers; cleanup itself can still take some time.
            self.startup.arrive(self.node.name)
            try:
                self.endpoint.close()
            except Exception as exc:
                result.update(status="failed", close_error=str(exc))
                self.emit("node_close_failed", error=str(exc))
        result.update(transmitted=self.transmitted, commands_applied=self.commands_applied)
        self.emit(
            "node_finished", **{key: value for key, value in result.items() if key not in {"name", "dev_eui"}}
        )
        return result


def run_fleet(config, *, endpoint_factory, duration=None, stop_event=None, echo=False, startup=None):
    """Run until stopped, or for a bounded experiment when duration is supplied.

    A failed USB endpoint does not stop its peers. ``None`` deliberately means
    a service lifetime; infinity is never serialized as an experiment value.
    """
    if duration is not None:
        if (
            isinstance(duration, bool)
            or not isinstance(duration, (int, float))
            or not math.isfinite(duration)
        ):
            raise ValueError("Duration must be a finite number of seconds")
        if not 0 < duration <= 86400:
            raise ValueError("Duration must be positive and at most one day")
    stop = stop_event or threading.Event()
    with state_ownership(config.state_directory):
        journal = Journal(config.journal, echo=echo)
        try:
            started = time.monotonic()
            deadline = math.inf if duration is None else started + duration
            journal.emit(
                "fleet_started",
                duration_seconds=duration,
                devices=len(config.devices),
                initial_quiet_seconds=config.initial_quiet_seconds,
            )
            with ThreadPoolExecutor(max_workers=len(config.devices), thread_name_prefix="sensor") as pool:
                startup = startup or StartupCoordinator(node.name for node in config.devices)
                workers = [
                    SensorWorker(
                        node,
                        config,
                        journal,
                        stop,
                        deadline,
                        endpoint_factory=endpoint_factory,
                        startup=startup,
                    )
                    for node in config.devices
                ]
                futures = [pool.submit(worker.run) for worker in workers]
                results = [future.result() for future in futures]
            summary = {
                "status": "failed" if any(node["status"] == "failed" for node in results) else "completed",
                "stopped": stop.is_set(),
                "elapsed_seconds": time.monotonic() - started,
                "nodes": results,
                "journal": str(config.journal),
            }
            journal.emit("fleet_finished", **summary)
            return summary
        finally:
            journal.close()


def preview(config, *, samples=3):
    """Describe fresh model observations without serial ports or state writes."""
    devices = []
    for node in config.devices:
        model = create_model(node.model, seed=node.seed, parameters=node.parameters)
        readings = [
            decode_telemetry(encode_telemetry(node.model, sequence, model.sample(sequence)))
            for sequence in range(samples)
        ]
        devices.append(
            {
                "name": node.name,
                "dev_eui": node.dev_eui,
                "port": node.port,
                "model": node.model,
                "activation": node.activation,
                "device_class": node.device_class,
                "interval_seconds": node.interval_seconds,
                "phase_seconds": node.phase_seconds,
                "samples": readings,
            }
        )
    return {
        "mode": "dry-run",
        "hardware_opened": False,
        "persistent_state_read": False,
        "initial_quiet_seconds": config.initial_quiet_seconds,
        "devices": devices,
    }
