import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np

from lorawan_gateway.backends.iq import IQCapture
from lorawan_gateway.cli import main


def test_cli_lists_sources_without_loading_optional_drivers():
    # A fresh process checks lazy imports, rather than relying on pytest's imports.
    script = """
import sys
from pathlib import Path
from lorawan_gateway.cli import main
main(['backends'])
assert 'gnuradio' not in sys.modules
assert 'SoapySDR' not in sys.modules
"""
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert set(json.loads(result.stdout)) >= {"file", "soapy"}


def test_companion_launcher_preserves_existing_block_paths(monkeypatch, tmp_path):
    from lorawan_gateway.grc import resource_directory
    from lorawan_gateway.grc.launcher import companion_environment

    monkeypatch.setenv("GRC_BLOCKS_PATH", str(tmp_path / "other-blocks"))
    env = companion_environment(tmp_path / "capture.npz")
    assert env["GRC_BLOCKS_PATH"].split(os.pathsep) == [
        str(resource_directory() / "blocks"),
        str(tmp_path / "other-blocks"),
    ]
    assert Path(env["LORAWAN_GRC_RECORDING"]).is_absolute()


def test_cli_replays_recording_and_resolves_toml_relative_path(tmp_path, capsys):
    original = tmp_path / "original.npz"
    IQCapture(np.ones(32, dtype=np.complex64), 2e6, 433920000).save(original)
    config = tmp_path / "replay.toml"
    config.write_text('[sdr]\nbackend="file"\npath="original.npz"\n')
    output = tmp_path / "fragment.npz"
    main(["capture", "--config", str(config), "--samples", "16", "--output", str(output)])
    assert len(IQCapture.load(output).samples) == 16
    assert "Saved 16" in capsys.readouterr().out


def test_codec_override_works_outside_checkout(tmp_path):
    from lorawan_gateway.lorawan import codec_path

    binary = codec_path()
    env = {**os.environ, "LORAWAN_CODEC": str(binary)}
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from lorawan_gateway.lorawan import join_request; assert len(join_request(bytes(16), 1, 2, 3)) == 23",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
