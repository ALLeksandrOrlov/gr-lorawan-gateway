"""Compile the shipped GRC graphs, then execute the generated Qt applications."""

import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from lorawan_gateway.backends.iq import IQCapture
from lorawan_gateway.grc import resource_directory
from lorawan_gateway.grc.launcher import companion_environment

pytestmark = pytest.mark.radio


@pytest.fixture(scope="module")
def generated(tmp_path_factory):
    root = tmp_path_factory.mktemp("grc")
    env = companion_environment()
    env.update(
        QT_QPA_PLATFORM="offscreen",
        XDG_STATE_HOME=str(root / "state"),
        XDG_CONFIG_HOME=str(root / "config"),
        XDG_CACHE_HOME=str(root / "cache"),
    )
    compiler = Path(sys.executable).parent / "grcc"
    examples = sorted((resource_directory() / "examples").glob("*.grc"))
    result = subprocess.run(
        [sys.executable, str(compiler), "-o", str(root), *map(str, examples)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    for example in examples:
        assert (root / example.with_suffix(".py").name).is_file()
    recording = root / "demo.npz"
    result = subprocess.run(
        [sys.executable, "-m", "lorawan_gateway.grc.demo_data", "--output", str(recording)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    env["LORAWAN_GRC_RECORDING"] = str(recording)
    return root, env


@pytest.mark.parametrize("example", ["lora_channel", "gateway_iq_file"])
def test_generated_companion_application_decodes_packets(generated, example):
    root, env = generated
    script = r"""
import importlib.util
import pathlib
import sys
import time
from PyQt5 import Qt
from gnuradio import blocks
import pmt

path = pathlib.Path(sys.argv[1])
spec = importlib.util.spec_from_file_location(path.stem, path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
app = Qt.QApplication([])
graph = getattr(module, path.stem)()
monitor = blocks.message_debug()
if path.stem == 'lora_channel':
    graph.set_noise_voltage(0.1)
    graph.set_frequency_offset_hz(250)
    graph.msg_connect((graph.lora_rx, 'out'), (monitor, 'store'))
    expected = {bytes.fromhex(graph.payload_hex)}
else:
    graph.msg_connect((graph.gateway_rx, 'out'), (monitor, 'store'))
    expected = {f'GRC SF{sf}'.encode()+bytes([0,255]) for sf in (7,9,12)}
graph.resize(1000, 680)
graph.show()
graph.start()
try:
    actual = set()
    deadline = time.monotonic()+12
    while time.monotonic() < deadline:
        app.processEvents()
        actual = {bytes(pmt.u8vector_elements(pmt.cdr(monitor.get_message(i))))
                  for i in range(monitor.num_messages())}
        if expected <= actual:
            break
        time.sleep(0.02)
    assert expected <= actual, (expected, actual)
    assert graph.grab().save(str(path.with_suffix('.png')))
finally:
    graph.stop()
    graph.wait()
    graph.close()
    app.processEvents()
print('GRC runtime PASS', path.stem)
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(root / f"{example}.py")],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / f"{example}.png").stat().st_size > 1000


def test_recording_source_rejects_wrong_frequency_and_sample_rate(tmp_path):
    from lorawan_gateway.grc.runtime import IQRecordingSource

    path = tmp_path / "capture.npz"
    IQCapture(np.ones(64, dtype=np.complex64), 2e6, 433920000).save(path)
    with pytest.raises(ValueError, match="center"):
        IQRecordingSource(path, center_frequency=434000000)
    IQCapture(np.ones(64, dtype=np.complex64), 3e6, 433920000).save(path)
    with pytest.raises(ValueError, match="integer multiple"):
        IQRecordingSource(path)
