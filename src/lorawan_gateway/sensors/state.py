"""Durable application state, separate from the endpoint's LoRaWAN session."""

import json
import os
import tempfile
from pathlib import Path

from .codec import COMMAND_PORT, MAX_INTERVAL, MIN_INTERVAL, decode_command, encode_telemetry, integer
from .models import create_model


class SensorState:
    """One worker owns one state file; fleet ownership is locked by the runner.

    A sample number is reserved before USB submission. A lost USB response can
    therefore leave a gap, but cannot cause a restarted process to reuse the
    uncertain sample number. These are application numbers, not LoRaWAN FCnt.
    """

    def __init__(self, config, directory):
        self.config = config
        self.path = Path(directory) / f"{config.dev_eui}.json"
        self.model = create_model(config.model, seed=config.seed, parameters=config.parameters)
        self.next_sequence = 0
        self.interval_seconds = config.interval_seconds
        self.applied_command_id = 0
        if self.path.exists():
            self._load()

    def _load(self):
        data = json.loads(self.path.read_text())
        if data.get("version") != 1 or data.get("dev_eui") != self.config.dev_eui:
            raise ValueError("Sensor state belongs to a different identity or format")
        self.next_sequence = integer(data.get("next_sequence"), "saved sequence", 0, 2**32)
        self.interval_seconds = integer(
            data.get("interval_seconds"), "saved interval", MIN_INTERVAL, MAX_INTERVAL
        )
        self.applied_command_id = integer(data.get("applied_command_id"), "saved command", 0, 2**32 - 1)

    def save(self):
        """Commit a whole state atomically; a failed write must stop this node."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "version": 1,
            "dev_eui": self.config.dev_eui,
            "next_sequence": self.next_sequence,
            "interval_seconds": self.interval_seconds,
            "applied_command_id": self.applied_command_id,
        }
        descriptor, temporary = tempfile.mkstemp(prefix=f".{self.path.name}.", dir=self.path.parent)
        try:
            with os.fdopen(descriptor, "w") as stream:
                json.dump(data, stream, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            # Persist the directory entry as well as the file contents.
            descriptor = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def prepare_sample(self):
        sequence = integer(self.next_sequence, "sample sequence", 0, 2**32 - 1)
        payload = encode_telemetry(
            self.config.model, sequence, self.model.sample(sequence), self.applied_command_id
        )
        self.next_sequence += 1
        self.save()
        return payload

    def apply_downlink(self, port, payload):
        """Apply increasing command IDs; duplicates preserve their first meaning."""
        if port != COMMAND_PORT:
            return {"status": "ignored_port", "port": port}
        command = decode_command(payload)
        identifier = command["command_id"]
        if identifier < self.applied_command_id:
            return {"status": "stale", **command}
        if identifier == self.applied_command_id:
            if command["interval_seconds"] != self.interval_seconds:
                raise ValueError("Command identifier reused with a different interval")
            return {"status": "duplicate", **command}
        self.interval_seconds = command["interval_seconds"]
        self.applied_command_id = identifier
        self.save()
        return {"status": "applied", **command}
