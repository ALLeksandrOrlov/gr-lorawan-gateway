"""Check reactor responsiveness and radio ownership without any RF hardware."""

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

from lorawan_gateway.forwarder import Downlink
from lorawan_gateway.radio import RadioProfile
from lorawan_gateway.service.runtime import GatewayService, ServiceLimits
from lorawan_gateway.service.worker import RadioWorker


class Radio:
    def __init__(self):
        self.owners = []
        self.transmitting = threading.Event()
        self.closed = False

    def __enter__(self):
        self.owners.append(threading.get_ident())
        return self

    def __exit__(self, *_):
        self.owners.append(threading.get_ident())
        self.closed = True

    def now(self):
        return time.monotonic()

    def receive(self):
        self.owners.append(threading.get_ident())
        return []

    def prepare(self, payload, profile):
        return SimpleNamespace(nbytes=32)

    def transmit(self, burst, transmission):
        self.owners.append(threading.get_ident())
        self.transmitting.set()
        time.sleep(0.08)
        self.transmitting.clear()
        return {"status": "completed"}


class Peer:
    def __init__(self, radio):
        self.radio = radio
        self.sent = False
        self.polls_during_transmit = 0
        self.acknowledgements = []

    def poll(self, timeout=0):
        self.polls_during_transmit += int(self.radio.transmitting.is_set())
        if self.sent:
            return []
        self.sent = True
        return [
            Downlink(
                b"ab",
                b"abc",
                RadioProfile(frequency=868900000, downlink=True),
                self.radio.now() + 0.06,
                2,
                self.radio.now(),
            )
        ]

    def acknowledge_downlink(self, request, error="NONE"):
        self.acknowledgements.append(error)

    def send_status(self, **_):
        pass

    def send_uplink(self, packet):
        pass


def test_reactor_keeps_polling_while_one_thread_owns_the_blocking_radio():
    radio = Radio()
    peer = Peer(radio)
    events = []

    async def run():
        async with RadioWorker(lambda: radio) as worker:
            service = GatewayService(
                radio,
                peer,
                lambda kind, **_: events.append(kind),
                ServiceLimits(minimum_lead=0.02, rx_to_tx=0.01),
            )
            await service.run_async(worker, threading.Event(), 0.22)
            assert service.transmitted == 1

    asyncio.run(run())
    assert peer.acknowledgements == ["NONE"]
    assert peer.polls_during_transmit >= 2
    assert radio.closed
    assert len(set(radio.owners)) == 1
    assert radio.owners[0] != threading.get_ident()
    assert "gateway_stopped" in events


def test_radio_failure_stops_sibling_tasks_and_closes_the_device():
    radio = Radio()
    peer = Peer(radio)
    stopped = threading.Event()

    def fail():
        raise OSError("disconnected")

    radio.receive = fail

    async def run():
        async with RadioWorker(lambda: radio) as worker:
            service = GatewayService(radio, peer, lambda *_a, **_k: None)
            await service.run_async(worker, stopped, 1)

    with pytest.raises(ExceptionGroup, match="TaskGroup"):
        asyncio.run(run())
    assert stopped.is_set()
    assert radio.closed
