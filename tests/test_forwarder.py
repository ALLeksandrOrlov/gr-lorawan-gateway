"""The packet-forwarder contract is exercised through real local UDP sockets."""

import base64
import errno
import json
import socket

import pytest

from lorawan_gateway.forwarder import (
    DownlinkRejected,
    GatewayClock,
    SemtechUDP,
    Uplink,
    parse_downlink,
)
from lorawan_gateway.radio import RadioProfile


def txpk(**changes):
    packet = {
        "imme": False,
        "tmst": 3_000_100,
        "freq": 868.9,
        "rfch": 0,
        "powe": 2,
        "modu": "LORA",
        "datr": "SF7BW125",
        "codr": "4/5",
        "ipol": True,
        "ncrc": True,
        "prea": 8,
        "size": 3,
        "data": "AQID",
    }
    packet.update(changes)
    return json.dumps({"txpk": packet}).encode()


def test_counter_wrap_preserves_receive_end_and_future_preamble_start():
    clock = GatewayClock(origin=100.0, initial_tmst=2**32 - 100)
    assert clock.to_tmst(100.0002) == 100
    assert clock.from_tmst(1_000_100, now=100.0002) == pytest.approx(101.0002)
    assert clock.from_tmst(2**32 - 200, now=100.0002) == pytest.approx(99.9999)
    # Restarting the GNU Radio receiver does not reset this gateway clock.
    assert clock.to_tmst(105.0) == 4_999_900


def test_downlink_is_the_server_payload_and_actual_requested_profile():
    request = parse_downlink(txpk(), token=b"ab", clock=GatewayClock(100, 100), now=100)
    assert request.payload == b"\x01\x02\x03"
    assert request.profile == RadioProfile(frequency=868_900_000, sf=7, downlink=True)
    assert request.start_time == 103
    assert request.power_dbm == 2
    assert request.token == b"ab"


def test_immediate_downlink_leaves_prepare_time_to_the_runtime():
    request = parse_downlink(txpk(imme=True, tmst=0), token=b"ab", clock=GatewayClock(100, 100), now=100)
    assert request.start_time is None


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"freq": 433.175}, "TX_FREQ"),
        ({"freq": 1e308}, "TX_FREQ"),
        ({"powe": 20}, "TX_POWER"),
        ({"tmms": 12345}, "GPS_UNLOCKED"),
        ({"tmst": 40_000_100}, "TOO_EARLY"),
        ({"tmst": 2**32 - 1_000_000}, "TOO_LATE"),
        ({"datr": "SF7BW250"}, "INTERNAL_ERROR"),
        ({"datr": "SF6BW125"}, "INTERNAL_ERROR"),
        ({"modu": "FSK"}, "INTERNAL_ERROR"),
        ({"ipol": False}, "INTERNAL_ERROR"),
        ({"ncrc": False}, "INTERNAL_ERROR"),
        ({"codr": "4/6"}, "INTERNAL_ERROR"),
        ({"prea": 10}, "INTERNAL_ERROR"),
        ({"size": 4}, "INTERNAL_ERROR"),
        ({"size": True}, "INTERNAL_ERROR"),
        ({"data": "!!!!"}, "INTERNAL_ERROR"),
        ({"rfch": 1}, "INTERNAL_ERROR"),
        ({"imme": 1}, "INTERNAL_ERROR"),
    ],
)
def test_unsupported_requests_never_reach_the_radio(changes, error):
    with pytest.raises(DownlinkRejected) as failure:
        parse_downlink(txpk(**changes), token=b"ab", clock=GatewayClock(100, 100), now=100)
    assert failure.value.error == error


def test_unpadded_base64_is_supported_but_size_is_still_checked():
    request = parse_downlink(txpk(data="AQI", size=2), token=b"ab", clock=GatewayClock(100, 100), now=100)
    assert request.payload == b"\x01\x02"


@pytest.mark.parametrize("document", [b"{", b"[]", b'{"txpk":null}', b'{"txpk":{},"txpk":{}}'])
def test_malformed_json_is_an_explicit_rejection(document):
    with pytest.raises(DownlinkRejected) as failure:
        parse_downlink(document, token=b"ab", clock=GatewayClock(100, 100), now=100)
    assert failure.value.error == "INTERNAL_ERROR"


def test_measured_signal_metrics_are_preserved_with_wire_precision():
    packet = Uplink(b"test", RadioProfile(frequency=868_900_000), 100, rssi=-82.3, snr=-3.21, channel=1)
    fields = packet.rxpk(GatewayClock(100, 100))
    assert fields["rssi"] == -82
    assert fields["lsnr"] == -3.2
    assert fields["chan"] == 1


@pytest.fixture
def udp_pair():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as bridge:
        bridge.bind(("127.0.0.1", 0))
        bridge.settimeout(1)
        events = []
        now = [100.0]
        with SemtechUDP(
            bridge.getsockname(),
            "0011223344556677",
            clock=GatewayClock(100, 100),
            now=lambda: now[0],
            emit=lambda kind, **values: events.append({"kind": kind, **values}),
        ) as forwarder:
            yield bridge, forwarder, events, now


def pull(bridge, forwarder):
    forwarder.poll()
    packet, peer = bridge.recvfrom(4096)
    assert packet[0] == 2 and packet[3] == 2
    assert packet[4:] == bytes.fromhex("0011223344556677")
    bridge.sendto(packet[:3] + b"\x04", peer)
    assert forwarder.poll(0.01) == []
    return peer


def test_uplink_keeps_phy_bytes_and_omits_unknown_signal_measurements(udp_pair):
    bridge, forwarder, events, now = udp_pair
    pull(bridge, forwarder)
    payload = bytes(range(32))
    forwarder.send_uplink(Uplink(payload, RadioProfile(frequency=868_900_000), 100.5))
    packet, peer = bridge.recvfrom(4096)
    assert packet[3] == 0
    fields = json.loads(packet[12:])["rxpk"][0]
    assert base64.b64decode(fields["data"]) == payload
    assert fields["tmst"] == 500_100
    assert fields["size"] == len(payload)
    assert fields["freq"] == 868.9
    assert fields["datr"] == "SF7BW125"
    assert "rssi" not in fields and "lsnr" not in fields
    assert "time" not in fields and "tmms" not in fields
    bridge.sendto(packet[:3] + b"\x01", peer)
    forwarder.poll(0.01)
    assert any(item["kind"] == "push_ack" for item in events)


def test_downlink_ack_is_scheduling_acceptance_and_duplicate_is_not_replayed(udp_pair):
    bridge, forwarder, events, now = udp_pair
    peer = pull(bridge, forwarder)
    message = b"\x02ab\x03" + txpk()
    bridge.sendto(message, peer)
    requests = forwarder.poll(0.01)
    assert len(requests) == 1
    forwarder.acknowledge_downlink(requests[0])
    ack = bridge.recvfrom(4096)[0]
    assert ack[:4] == b"\x02ab\x05"
    assert json.loads(ack[12:]) == {"txpk_ack": {"error": "NONE"}}
    bridge.sendto(message, peer)
    assert forwarder.poll(0.01) == []
    assert bridge.recvfrom(4096)[0] == ack
    assert not any(item["kind"] == "rf_transmitted" for item in events)


def test_rejected_downlink_returns_error_without_scheduling(udp_pair):
    bridge, forwarder, events, now = udp_pair
    peer = pull(bridge, forwarder)
    bridge.sendto(b"\x02ab\x03" + txpk(freq=433.175), peer)
    assert forwarder.poll(0.01) == []
    ack = bridge.recvfrom(4096)[0]
    assert json.loads(ack[12:])["txpk_ack"]["error"] == "TX_FREQ"


def test_foreign_peer_cannot_inject_downlinks(udp_pair):
    bridge, forwarder, events, now = udp_pair
    peer = pull(bridge, forwarder)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as stranger:
        stranger.sendto(b"\x02ab\x03" + txpk(), peer)
    assert forwarder.poll(0.01) == []


def test_ack_tokens_are_correlated_and_expire_without_resending(udp_pair):
    bridge, forwarder, events, now = udp_pair
    peer = pull(bridge, forwarder)
    forwarder.send_uplink(Uplink(b"hello", RadioProfile(frequency=868_900_000), 100.0))
    bridge.recvfrom(4096)
    bridge.sendto(b"\x02zz\x01", peer)
    forwarder.poll(0.01)
    assert any(item["kind"] == "unexpected_ack" for item in events)
    now[0] = 103.0
    forwarder.poll()
    assert any(item["kind"] == "ack_timeout" and item["message"] == "push" for item in events)
    bridge.settimeout(0.01)
    with pytest.raises(TimeoutError):
        bridge.recvfrom(4096)


def test_gateway_status_uses_explicit_successful_radio_transmission_count(udp_pair):
    bridge, forwarder, events, now = udp_pair
    pull(bridge, forwarder)
    forwarder.send_status(tx_count=7)
    packet = bridge.recvfrom(4096)[0]
    status = json.loads(packet[12:])["stat"]
    assert status["txnb"] == 7
    assert "lati" not in status and "long" not in status


def test_duplicate_before_scheduler_decision_is_returned_only_once(udp_pair):
    bridge, forwarder, events, now = udp_pair
    peer = pull(bridge, forwarder)
    message = b"\x02ab\x03" + txpk()
    bridge.sendto(message, peer)
    bridge.sendto(message, peer)
    requests = forwarder.poll(0.01)
    assert len(requests) == 1
    forwarder.acknowledge_downlink(requests[0], "TOO_LATE")
    assert json.loads(bridge.recvfrom(4096)[0][12:])["txpk_ack"]["error"] == "TOO_LATE"
    with pytest.raises(ValueError, match="outstanding"):
        forwarder.acknowledge_downlink(requests[0])


def test_queue_capacity_rejects_new_work_without_evicting_pending_work(udp_pair):
    bridge, forwarder, events, now = udp_pair
    peer = pull(bridge, forwarder)
    forwarder.max_pending = 1
    bridge.sendto(b"\x02ab\x03" + txpk(), peer)
    request = forwarder.poll(0.01)[0]
    bridge.sendto(b"\x02cd\x03" + txpk(), peer)
    assert forwarder.poll(0.01) == []
    assert json.loads(bridge.recvfrom(4096)[0][12:])["txpk_ack"]["error"] == "COLLISION_PACKET"
    forwarder.acknowledge_downlink(request)
    assert json.loads(bridge.recvfrom(4096)[0][12:])["txpk_ack"]["error"] == "NONE"


def test_server_can_reuse_token_for_distinct_completed_requests(udp_pair):
    bridge, forwarder, events, now = udp_pair
    peer = pull(bridge, forwarder)
    for payload in ("AQID", "BAUG"):
        bridge.sendto(b"\x02ab\x03" + txpk(data=payload), peer)
        request = forwarder.poll(0.01)[0]
        assert request.payload == base64.b64decode(payload)
        forwarder.acknowledge_downlink(request)
        bridge.recvfrom(4096)


class InterruptOnce:
    """Inject an operating-system network outage, then resume the real socket."""

    def __init__(self, wrapped, operation):
        self.wrapped = wrapped
        self.operation = operation
        self.failed = False

    def __getattr__(self, name):
        if name == self.operation:

            def interrupted(*args):
                if not self.failed:
                    self.failed = True
                    raise ConnectionRefusedError(errno.ECONNREFUSED, "Bridge is restarting")
                return getattr(self.wrapped, name)(*args)

            return interrupted
        return getattr(self.wrapped, name)


def test_outage_drops_uplink_once_and_recovers_without_replaying_it(udp_pair):
    bridge, forwarder, events, now = udp_pair
    pull(bridge, forwarder)
    forwarder._socket = InterruptOnce(forwarder._socket, "send")
    profile = RadioProfile(frequency=868_900_000)
    assert forwarder.send_uplink(Uplink(b"lost", profile, 100)) is None
    assert forwarder.send_uplink(Uplink(b"next", profile, 100)) is not None
    packet = bridge.recvfrom(4096)[0]
    assert base64.b64decode(json.loads(packet[12:])["rxpk"][0]["data"]) == b"next"
    assert any(event["kind"] == "network_unavailable" for event in events)
    assert sum(event["kind"] == "uplink_forwarded" for event in events) == 1


def test_temporary_receive_error_keeps_gateway_polling(udp_pair):
    bridge, forwarder, events, now = udp_pair
    peer = pull(bridge, forwarder)
    forwarder._socket = InterruptOnce(forwarder._socket, "recv")
    bridge.sendto(b"\x02ab\x03" + txpk(), peer)
    assert forwarder.poll(0.01) == []
    assert len(forwarder.poll(0.01)) == 1
    assert any(event["kind"] == "network_unavailable" for event in events)


def test_radio_reception_is_counted_even_when_network_send_fails(udp_pair):
    bridge, forwarder, events, now = udp_pair
    pull(bridge, forwarder)
    forwarder._socket = InterruptOnce(forwarder._socket, "send")
    profile = RadioProfile(frequency=868_900_000)
    forwarder.send_uplink(Uplink(b"lost", profile, 100))
    forwarder.send_uplink(Uplink(b"next", profile, 100))
    status = forwarder.statistics.status(0)
    assert status["rxnb"] == status["rxok"] == 2
    assert status["rxfw"] == 1
