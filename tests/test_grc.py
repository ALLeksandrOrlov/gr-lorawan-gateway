"""The running receiver must use freshly generated code from the canonical GRC."""

import subprocess
import sys

import pytest

from lorawan_gateway.grc.launcher import companion_environment

pytestmark = pytest.mark.radio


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
