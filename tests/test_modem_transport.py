"""The host must never repeat an uncertain modem transmission."""

from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from lorawan_gateway.modem.transport import DongLoRaTransport


class Session:
    def __init__(self):
        self.sent = []

    def transmit(self, payload, *, skip_cad, timeout):
        self.sent.append((payload, skip_cad))
        raise TimeoutError("TX_DONE lost")


def test_uncertain_transmission_is_submitted_once():
    session = Session()
    with DongLoRaTransport(session, record=lambda **values: None) as modem:
        modem.start_transmit(b"example")
        with pytest.raises(TimeoutError, match="TX_DONE lost"):
            modem.transmission.result(timeout=2)
    assert session.sent == [(b"example", True)]


def test_second_transmission_cannot_replace_an_unfinished_one():
    with DongLoRaTransport(Session(), record=lambda **values: None) as modem:
        modem.transmission = Future()
        with pytest.raises(RuntimeError, match="unfinished"):
            modem.start_transmit(b"example")


def test_configuration_refusal_is_an_error():
    session = SimpleNamespace(set_config=lambda config: SimpleNamespace(result=2, current=config))
    with DongLoRaTransport(session, record=lambda **values: None) as modem:
        with pytest.raises(RuntimeError, match="configuration"):
            modem.configure(868900000, 7, 8, False)


def test_unconfigured_modem_is_already_in_standby():
    with DongLoRaTransport(SimpleNamespace(), record=lambda **values: None) as modem:
        modem.standby()
