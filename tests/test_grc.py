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


def test_working_receiver_uses_fresh_grc_source(tmp_path):
    """Changing the shipped graph changes the receiver used by the gateway."""
    script = r"""
import pathlib
import shutil
import sys
from lorawan_gateway.grc import resource_directory
from lorawan_gateway.grc import generated
from lorawan_gateway.phy import GatewayReceiver, LoRaRx
from lorawan_gateway.radio import RadioProfile

root = pathlib.Path(sys.argv[1])
resources = root / 'resources'
shutil.copytree(resource_directory() / 'hier', resources / 'hier')
shutil.copytree(resource_directory() / 'blocks', resources / 'blocks')
graph = resources / 'hier/lora_rx.grc'
graph.write_text(graph.read_text().replace('working PHY', 'Edited canonical receiver'))
bank_source = resources / 'hier/gateway_rx.grc'
bank_source.write_text(bank_source.read_text().replace('Two-channel LoRa gateway receiver', 'Edited gateway bank'))
generated.resource_directory = lambda: resources
first = LoRaRx(RadioProfile(sf=7))
second = LoRaRx(RadioProfile(sf=12))
assert 'Edited canonical receiver' in first.name()
assert type(first) is type(second)
assert first.get_profile().sf == 7 and second.get_profile().sf == 12
output = pathlib.Path(type(first)._generated_workspace.name)
assert (output / 'lora_rx.py').is_file()
assert str(output) in type(first).__init__.__code__.co_filename
from gnuradio import blocks, gr
parent = gr.top_block()
monitor = blocks.message_debug()
parent.msg_connect((first, 'timing'), (monitor, 'store'))
bank = GatewayReceiver(frequencies=(868900000, 869100000), center_frequency=869000000)
assert bank.name() == 'Edited gateway bank'
assert len(bank.filters) == 2 and len(bank.receivers) == 12
assert {p.sf for p, _, _ in bank.receivers} == set(range(7, 13))
assert bank.packets() == [] and bank.frames() == []
assert pathlib.Path(type(bank).__init__.__code__.co_filename).name == 'gateway_rx.py'
print(output)
"""
    env = companion_environment()
    env["LWG_GENERATED_DIRECTORY"] = str(tmp_path / "generated")
    outputs = []
    for attempt in range(2):
        result = subprocess.run(
            [sys.executable, "-c", script, str(tmp_path / str(attempt))],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        outputs.append(result.stdout.strip())
    assert outputs[0] != outputs[1]
    assert not list((tmp_path / "generated").iterdir())
