"""The deployable gateway has a single, explicit HackRF hardware profile."""

import pytest

from lorawan_gateway.service.config import GatewayConfig


@pytest.mark.parametrize("settings", [{"driver": "uhd"}, {"driver": "rtlsdr"}, {}])
def test_other_sdr_drivers_are_rejected(settings):
    with pytest.raises(ValueError, match="HackRF only"):
        GatewayConfig(device_args=settings)


def test_hackrf_serial_can_select_one_of_several_connected_hackrfs():
    config = GatewayConfig(device_args={"driver": "hackrf", "serial": "test-serial"})
    assert config.device_args["serial"] == "test-serial"


def test_remote_sdr_settings_are_rejected():
    with pytest.raises(ValueError, match="only driver and serial"):
        GatewayConfig(device_args={"driver": "hackrf", "remote": "example"})
