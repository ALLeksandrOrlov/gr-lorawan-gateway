"""Exercise server-directed scheduling with a deterministic radio clock."""

from concurrent.futures import Future
from types import SimpleNamespace

from lorawan_gateway.radio import RadioProfile
from lorawan_gateway.service.runtime import GatewayService, ServiceLimits


class Radio:
    def __init__(self):
        self.time = 100.0
        self.prepared = []
        self.sent = []
        self.uplinks = []
        self.prepare_delay = 0.0

    def now(self):
        return self.time

    def prepare(self, payload, profile):
        self.prepared.append(payload)
        self.time += self.prepare_delay
        return SimpleNamespace(nbytes=32, payload=payload)

    def receive(self):
        result, self.uplinks = self.uplinks, []
        return result

    def transmit(self, burst, transmission):
        self.sent.append((burst.payload, transmission.start_time))
        self.time = transmission.end_time + 0.3
        return {"status": "completed", "timing": "host_best_effort"}


class Forwarder:
    def __init__(self):
        self.acks = []
        self.uplinks = []

    def acknowledge_downlink(self, request, error="NONE"):
        self.acks.append((request.token, error))

    def send_uplink(self, packet):
        self.uplinks.append(packet)


def request(token=b"ab", start=102.0):
    return SimpleNamespace(
        token=token,
        payload=b"server-built LoRaWAN bytes",
        start_time=start,
        profile=RadioProfile(frequency=868_900_000, sf=7, downlink=True),
        power_dbm=2,
        received_at=100.0,
    )


def service(**limits):
    radio, forwarder, events = Radio(), Forwarder(), []

    class InlineExecutor:
        def submit(self, operation, *args):
            future = Future()
            try:
                future.set_result(operation(*args))
            except Exception as exc:
                future.set_exception(exc)
            return future

    runtime = GatewayService(
        radio,
        forwarder,
        lambda kind, **fields: events.append((kind, fields)),
        ServiceLimits(**limits),
        prepare_executor=InlineExecutor(),
    )
    return runtime, radio, forwarder, events


def test_server_packet_is_sent_once_at_requested_time():
    runtime, radio, forwarder, events = service()
    runtime.schedule(request())
    assert forwarder.acks == [(b"ab", "NONE")]
    assert radio.prepared == [request().payload]
    assert not radio.sent
    radio.time = 101.9
    assert runtime.transmit_due()
    assert radio.sent == [(request().payload, 102.0)]
    assert not runtime.transmit_due()
    assert events[-1][0] == "tx_completed"


def test_late_or_conflicting_requests_never_transmit():
    runtime, radio, forwarder, _ = service()
    runtime.schedule(request(start=100.05))
    runtime.schedule(request(token=b"cd"))
    runtime.schedule(request(token=b"ef", start=102.01))
    assert forwarder.acks == [(b"ab", "TOO_LATE"), (b"cd", "NONE"), (b"ef", "COLLISION_PACKET")]
    assert len(radio.prepared) == 1


def test_expensive_encoding_cannot_ack_an_impossible_deadline():
    runtime, radio, forwarder, _ = service()
    radio.prepare_delay = 2.0
    runtime.schedule(request())
    assert forwarder.acks == [(b"ab", "TOO_LATE")]
    assert not runtime.pending


def test_class_c_immediate_uses_preparation_lead():
    runtime, radio, forwarder, _ = service(immediate_lead=1.5)
    runtime.schedule(request(start=None))
    assert runtime.pending[0].transmission.start_time == 101.5
    assert forwarder.acks[-1][1] == "NONE"


def test_queue_capacity_does_not_drop_an_already_accepted_packet():
    runtime, radio, forwarder, _ = service(max_pending=1)
    runtime.schedule(request())
    runtime.schedule(request(token=b"cd", start=105.0))
    assert forwarder.acks[-1] == (b"cd", "COLLISION_PACKET")
    assert len(runtime.pending) == 1


def test_expired_transmission_is_diagnosed_without_late_rf():
    runtime, radio, forwarder, events = service()
    runtime.schedule(request())
    radio.time = 102.1
    assert runtime.transmit_due()
    assert not radio.sent
    assert events[-1][0] == "tx_missed"


def test_failed_preparation_is_rejected_and_does_not_reserve_airtime():
    runtime, radio, forwarder, _ = service()

    def fail(*args):
        raise RuntimeError("encoder failed")

    radio.prepare = fail
    runtime.schedule(request())
    assert forwarder.acks[-1][1] != "NONE"
    assert not runtime.pending


def test_compensated_radio_has_setup_time_before_early_activation():
    runtime, radio, _, _ = service(rx_to_tx=0.2)
    runtime.schedule(request())
    radio.time = 101.8
    assert runtime.transmit_due()
    assert radio.sent[0][1] == 102.0


def test_preparation_of_later_packet_does_not_block_accepted_transmission():
    runtime, radio, forwarder, _ = service()
    runtime.schedule(request())
    unfinished = Future()
    runtime._executor = SimpleNamespace(submit=lambda *args: unfinished)
    radio.time = 101.7
    runtime.schedule(request(token=b"cd", start=110.0))
    assert len(runtime.preparing) == 1
    assert forwarder.acks == [(b"ab", "NONE")]
    radio.time = 101.9
    assert runtime.transmit_due()
    assert radio.sent == [(request().payload, 102.0)]
    unfinished.set_result(SimpleNamespace(nbytes=32, payload=request().payload))
    runtime.finish_preparations()
    assert forwarder.acks[-1] == (b"cd", "NONE")


def test_late_encoder_result_never_enters_transmit_queue():
    runtime, radio, forwarder, _ = service()
    unfinished = Future()
    runtime._executor = SimpleNamespace(submit=lambda *args: unfinished)
    runtime.schedule(request())
    radio.time = 102.0
    runtime.finish_preparations()
    assert unfinished.cancelled()
    assert not runtime.pending
    assert forwarder.acks == [(b"ab", "TOO_LATE")]
