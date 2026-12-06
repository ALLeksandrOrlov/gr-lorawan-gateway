"""Bounded asynchronous capture of HackRF samples before GNU Radio processing."""

import json
import queue
import threading
import time
from pathlib import Path

import numpy as np


class IQRecorder:
    """Store signed interleaved I/Q bytes and sample-indexed host observations.

    HackRF CF32 conversion is reversible with a driver-specific scale. Reject a
    different scaling instead of silently quantizing the diagnostic evidence.
    A slow disk stops the experiment rather than dropping recording buffers.
    """

    def __init__(self, directory, radio):
        root = Path(directory)
        root.mkdir(parents=True, exist_ok=True)
        self.path = root / f"epoch-{radio.epoch:04d}"
        self.radio = radio
        self.pending = queue.Queue(maxsize=1024)
        self.error = None
        self.samples = 0
        self.next_observation = 0
        self.metadata = {
            "format": "ci8",
            "scale": None,
            "sample_rate": radio.sample_rate,
            "center_frequency": radio.center_frequency,
            "epoch": radio.epoch,
            "clock": "host_monotonic_uncalibrated",
            "complete": False,
        }
        with self.path.with_suffix(".json").open("x") as metadata:
            metadata.write(json.dumps(self.metadata, indent=2))
        self.worker = threading.Thread(target=self._write, name="iq-recording")
        self.worker.start()

    def append(self, samples):
        if self.error is not None:
            raise RuntimeError("IQ recording failed") from self.error
        values = samples.view(np.float32)
        scales = [self.metadata["scale"]] if self.metadata["scale"] else [127, 128]
        for scale in scales:
            rounded = np.rint(values * scale)
            if np.all((rounded >= -128) & (rounded <= 127)):
                packed = rounded.astype(np.int8)
                restored = packed.astype(np.float32) * np.float32(1 / scale)
                if np.array_equal(values, restored):
                    # Silence carries no evidence of the driver's scale.
                    if np.any(values):
                        self.metadata["scale"] = scale
                    break
        else:
            self.error = ValueError("HackRF IQ is not losslessly representable as ci8")
            raise self.error
        observation = None
        if self.samples >= self.next_observation:
            observation = {
                "sample_start": self.samples,
                "host_time": time.monotonic(),
                "radio": self.radio.rx_observation(),
            }
            self.next_observation = self.samples + self.radio.sample_rate // 10
        try:
            self.pending.put_nowait((packed.tobytes(), observation))
        except queue.Full as exc:
            self.error = RuntimeError("IQ recording queue overflow; experiment invalid")
            raise self.error from exc
        self.samples += len(samples)

    def _write(self):
        try:
            with (
                self.path.with_suffix(".ci8").open("xb", buffering=1048576) as output,
                self.path.with_suffix(".jsonl").open("x") as journal,
            ):
                while True:
                    item = self.pending.get()
                    if item is None:
                        break
                    data, observation = item
                    output.write(data)
                    if observation is not None:
                        journal.write(json.dumps(observation) + "\n")
        except BaseException as exc:
            self.error = exc

    def close(self):
        while self.worker.is_alive():
            try:
                self.pending.put(None, timeout=0.1)
                break
            except queue.Full:
                continue
        self.worker.join()
        self.metadata.update(
            samples=self.samples, complete=self.error is None, final_observation=self.radio.rx_observation()
        )
        if self.metadata["scale"] is None:
            self.metadata["scale"] = 128
        self.path.with_suffix(".json").write_text(json.dumps(self.metadata, indent=2))
        if self.error is not None:
            raise RuntimeError("IQ recording failed") from self.error
