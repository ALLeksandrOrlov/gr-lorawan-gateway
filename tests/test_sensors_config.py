"""Fleet identity and device-model checks occur before opening a serial port."""

import pytest

from lorawan_gateway.sensors.config import DeviceConfig, FleetConfig, load_config
from lorawan_gateway.sensors.fleet import preview


def test_arbitrary_third_device_is_a_configuration_change(tmp_path):
    configuration = tmp_path / "fleet.toml"
    configuration.write_text(
        "\n".join(
            f'[[devices]]\nname="node{index}"\nport="/dev/node{index}"\n'
            f'dev_eui="{index:016x}"\nmodel="contact"\n'
            for index in (1, 2, 3)
        )
    )
    config = load_config(configuration)
    document = preview(config)
    assert len(document["devices"]) == 3
    assert document["hardware_opened"] is False
    assert not config.state_directory.exists()
    assert document["devices"][2]["dev_eui"] == "0000000000000003"


def test_environment_and_cli_override_precedence(tmp_path, monkeypatch):
    path = tmp_path / "fleet.toml"
    path.write_text(
        '[[devices]]\nname="one"\nport="/dev/example"\n'
        'port_env="TEST_SERIAL_PORT"\ndev_eui="0000000000000001"\n'
    )
    monkeypatch.setenv("TEST_SERIAL_PORT", "/dev/environment")
    assert load_config(path).devices[0].port == "/dev/environment"
    config = load_config(path, ports={"one": "/dev/explicit"}, activation="join")
    assert config.devices[0].port == "/dev/explicit"
    assert config.devices[0].activation == "join"
    with pytest.raises(ValueError, match="unknown"):
        load_config(path, ports={"absent": "/dev/no"})


@pytest.mark.parametrize("same", ["name", "port", "dev_eui"])
def test_two_workers_cannot_share_a_port_or_identity(same):
    first = dict(name="one", port="/dev/one", dev_eui="0000000000000001")
    second = dict(name="two", port="/dev/two", dev_eui="0000000000000002")
    second[same] = first[same]
    with pytest.raises(ValueError, match="distinct"):
        FleetConfig((DeviceConfig(**first), DeviceConfig(**second)))


@pytest.mark.parametrize(
    "settings",
    [
        {"interval_seconds": True},
        {"phase_seconds": float("nan")},
        {"model": "unknown"},
        {"parameters": {"typo": 1}},
        {"device_class": "B"},
        {"activation": "automatic"},
    ],
)
def test_bad_settings_do_not_reach_hardware(settings):
    with pytest.raises(ValueError):
        DeviceConfig("one", "/dev/one", "0000000000000001", **settings)
