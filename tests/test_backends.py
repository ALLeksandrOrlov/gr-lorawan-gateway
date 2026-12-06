from types import SimpleNamespace

import numpy as np
import pytest

from lorawan_gateway.backends import create_source
from lorawan_gateway.backends.base import BackendError
from lorawan_gateway.backends.iq import IQCapture
from lorawan_gateway.backends.soapy import SoapySource
from lorawan_gateway.config import SDRConfig, load_config


def test_capture_file_roundtrip_and_replay(tmp_path):
    path = tmp_path / "capture.npz"
    original = IQCapture(np.arange(100, dtype=np.float32).astype(np.complex64), 8e6, 433920000, 0)
    original.save(path)
    source = create_source(SDRConfig(backend="file", path=path))
    replayed = source.capture(50)
    np.testing.assert_array_equal(replayed.samples, original.samples[:50])
    assert replayed.start_time_ns == 0 and replayed.sample_rate == 8e6
    with pytest.raises(ValueError):
        source.capture(101)


def test_config_rejects_typos_and_resolves_recording_path(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[sdr]\nbackend="file"\npath="capture.npz"\n')
    assert load_config(path).sdr.path == tmp_path / "capture.npz"
    for content in (
        "[lab]\nnoize_voltage=1",
        "[lab]\nnoise_voltage=nan",
        "[sdr]\nchannel=-1",
        "[oops]\nx=1",
        "[lab]\nseed=true",
    ):
        path.write_text(content)
        with pytest.raises(ValueError):
            load_config(path)


def test_third_party_source_entry_point(monkeypatch):
    import lorawan_gateway.backends as backends

    entry = SimpleNamespace(name="custom", value="test:Source", load=lambda: lambda cfg: cfg)
    monkeypatch.setattr(backends, "entry_points", lambda **kwargs: [entry])
    config = SDRConfig(backend="custom")
    assert create_source(config) is config
    entry.name = "soapy"
    with pytest.raises(BackendError, match="Duplicate"):
        create_source(config)


class FakeDevice:
    def __init__(self, mode="normal"):
        self.mode = mode
        self.offset = 0
        self.closed = self.stopped = False

    def getNumChannels(self, direction):
        return 1

    def setSampleRate(self, *args):
        pass

    def setFrequency(self, *args):
        pass

    def setGain(self, *args):
        pass

    def getSampleRate(self, *args):
        return 8e6

    def getFrequency(self, *args):
        return 433920000

    def setupStream(self, *args):
        return object()

    def activateStream(self, *args):
        return 0

    def deactivateStream(self, *args):
        self.stopped = True

    def closeStream(self, *args):
        self.closed = True

    def readStream(self, stream, buffers, count, **kwargs):
        # Short reads are legal; timestamp discontinuities and errors are not hidden.
        count = min(count, 7)
        buffers[0][:count] = 1 + 2j
        time = 1000 + round(self.offset * 1e9 / 8e6)
        if self.offset and self.mode == "gap":
            time += 10000
        self.offset += count
        return SimpleNamespace(
            ret=-4 if self.mode == "error" else count, flags=0 if self.mode == "untimed" else 1, timeNs=time
        )


@pytest.mark.parametrize("mode", ["normal", "untimed", "gap", "error"])
def test_soapy_reads_partial_buffers_preserves_time_and_closes_stream(monkeypatch, mode):
    import lorawan_gateway.backends.soapy as soapy

    device = FakeDevice(mode)
    api = SimpleNamespace(
        Device=lambda args: device, SOAPY_SDR_RX=0, SOAPY_SDR_CF32="CF32", SOAPY_SDR_HAS_TIME=1
    )
    monkeypatch.setattr(soapy, "soapy_module", lambda: api)
    source = SoapySource(SDRConfig(device_args={"driver": "fake"}))
    if mode in ("gap", "error"):
        with pytest.raises(BackendError):
            source.capture(20)
    else:
        capture = source.capture(20)
        np.testing.assert_array_equal(capture.samples, np.full(20, 1 + 2j, dtype=np.complex64))
        assert capture.start_time_ns == (1000 if mode == "normal" else None)
    assert device.stopped and device.closed
