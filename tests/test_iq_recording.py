"""A recording must preserve every original HackRF sample exactly."""

import json
from types import SimpleNamespace

import numpy as np
import pytest

from lorawan_gateway.hardware.recording import IQRecorder


def radio():
    return SimpleNamespace(
        epoch=1, sample_rate=8000000, center_frequency=869000000, rx_observation=lambda: {"samples_read": 256}
    )


@pytest.mark.parametrize("scale", [127, 128])
def test_recording_roundtrips_all_signed_byte_values(tmp_path, scale):
    raw = np.arange(-128, 128, dtype=np.int16).astype(np.int8)
    samples = raw.astype(np.float32).view(np.complex64) * np.float32(1 / scale)
    recorder = IQRecorder(tmp_path, radio())
    recorder.append(np.zeros(4, dtype=np.complex64))
    recorder.append(samples[:17])
    recorder.append(samples[17:])
    recorder.close()
    assert (tmp_path / "epoch-0001.ci8").read_bytes() == bytes(8) + raw.tobytes()
    metadata = json.loads((tmp_path / "epoch-0001.json").read_text())
    assert metadata["complete"] and metadata["samples"] == 132
    assert metadata["scale"] == scale


def test_recording_rejects_lossy_conversion(tmp_path):
    recorder = IQRecorder(tmp_path, radio())
    try:
        with pytest.raises(ValueError, match="losslessly"):
            recorder.append(np.array([0.123 + 0.456j], dtype=np.complex64))
    finally:
        with pytest.raises(RuntimeError, match="recording failed"):
            recorder.close()


def test_writer_failure_invalidates_capture_without_overwriting_evidence(tmp_path):
    existing = tmp_path / "epoch-0001.ci8"
    existing.write_bytes(b"previous capture")
    recorder = IQRecorder(tmp_path, radio())
    recorder.worker.join(timeout=2)
    assert not recorder.worker.is_alive()
    with pytest.raises(RuntimeError, match="recording failed"):
        recorder.append(np.zeros(4, dtype=np.complex64))
    with pytest.raises(RuntimeError, match="recording failed"):
        recorder.close()
    assert existing.read_bytes() == b"previous capture"
    metadata = json.loads((tmp_path / "epoch-0001.json").read_text())
    assert metadata["complete"] is False
