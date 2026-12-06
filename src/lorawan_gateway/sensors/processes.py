"""Own each RadioLib stack in a separate process and coordinate fleet startup.

RadioLib's receive flag and AES engine are process-global. Each child therefore
owns one node, serial connection and state directory. A shared startup gate
keeps periodic telemetry silent until every join or restore attempt finishes.
"""

import multiprocessing
import queue
import signal
import time
from contextlib import closing
from dataclasses import replace

from .fleet import Journal, run_fleet, state_ownership


class StartupGate:
    def __init__(self, context, names):
        self.names = tuple(names)
        self.arrived = context.Array("b", len(self.names), lock=False)
        self.release_time = context.Value("d", 0, lock=False)
        self.lock = context.Lock()

    def arrive(self, name):
        with self.lock:
            self.arrived[self.names.index(name)] = 1
            if all(self.arrived) and self.release_time.value == 0:
                # The last JoinAccept reaches its endpoint before the SDR
                # gateway finishes draining TX silence and resumes reception.
                # Keep the first application uplink outside that turnaround.
                self.release_time.value = time.monotonic() + 1

    @property
    def released_at(self):
        with self.lock:
            return self.release_time.value or None


def _run_device(config, node, stop, gate, results, duration, echo):
    """Spawn entry point; native libraries and USB are opened only in the child."""
    from ..modem.endpoint import RadioLibEndpoint

    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    directory = config.state_directory / node.name
    selected = replace(
        config,
        devices=(node,),
        state_directory=directory,
        journal=config.journal.with_name(f"{node.name}.jsonl"),
    )

    def endpoint_factory(device, **options):
        return RadioLibEndpoint(device, state_directory=directory, **options)

    try:
        report = run_fleet(
            selected,
            duration=duration,
            stop_event=stop,
            endpoint_factory=endpoint_factory,
            startup=gate,
            echo=echo,
        )
        results.put(report["nodes"][0])
    except Exception as exc:
        results.put(dict(name=node.name, dev_eui=node.dev_eui, status="failed", error=str(exc)))
    finally:
        gate.arrive(node.name)


def run_sensors(config, *, duration=None, stop_event=None, echo=False):
    """Launch one OS process per modem, preserving independent failure results."""
    if duration is not None and (type(duration) not in {int, float} or not 0 < duration <= 86400):
        raise ValueError("Duration must be positive, finite and at most one day")
    context = multiprocessing.get_context("spawn")
    stop = context.Event()
    gate = StartupGate(context, (node.name for node in config.devices))
    results = context.Queue()
    children = []
    received = {}
    started = time.monotonic()
    ownership = config.state_directory
    if len(config.devices) == 1:
        ownership = ownership / config.devices[0].name / ".supervisor"
    with state_ownership(ownership), closing(Journal(config.journal, echo=echo)) as journal:
        journal.emit(
            "fleet_started",
            devices=len(config.devices),
            duration_seconds=duration,
            stack="RadioLib on PC",
            radio="DongLoRa",
        )
        try:
            for node in config.devices:
                process = context.Process(
                    target=_run_device,
                    args=(config, node, stop, gate, results, duration, echo),
                    name=f"sensor-{node.name}",
                )
                process.start()
                children.append((node, process))
            while any(process.is_alive() for _, process in children):
                if stop_event is not None and stop_event.is_set():
                    stop.set()
                # A child killed outside normal cleanup must release its peers.
                for node, process in children:
                    if process.exitcode is not None:
                        gate.arrive(node.name)
                time.sleep(0.05)
        finally:
            stop.set()
            for _, process in children:
                process.join(timeout=45)
                if process.is_alive():
                    process.kill()
                    process.join(timeout=5)
        for _ in children:
            try:
                result = results.get(timeout=0.1)
            except queue.Empty:
                break
            received[result["name"]] = result
        results.close()
        nodes = [
            received.get(
                node.name,
                dict(
                    name=node.name,
                    dev_eui=node.dev_eui,
                    status="failed",
                    error=f"Worker exited with code {process.exitcode}",
                ),
            )
            for node, process in children
        ]
        summary = dict(
            status="failed" if any(node["status"] == "failed" for node in nodes) else "completed",
            stopped=bool(stop_event is not None and stop_event.is_set()),
            elapsed_seconds=time.monotonic() - started,
            nodes=nodes,
            journal=str(config.journal),
        )
        journal.emit("fleet_finished", **summary)
        return summary
