"""Single-owner, bounded Semtech UDP transport for a local/private network.

Each call performs finite work and no retransmission of an uplink. The caller
owns scheduling; this module never opens an SDR or transmits over the radio.
Connected UDP restricts inbound datagrams to the configured server endpoint.
"""

import errno
import hashlib
import json
import secrets
import select
import socket
import time
from collections import OrderedDict
from dataclasses import replace

from ..radio import RU864_CHANNELS
from .clock import GatewayClock, finite_time
from .protocol import MAX_DATAGRAM, TX_ERRORS, Downlink, DownlinkRejected, Uplink, parse_downlink
from .statistics import GatewayStatistics

PUSH_DATA, PUSH_ACK, PULL_DATA, PULL_RESP, PULL_ACK, TX_ACK = range(6)
TRANSIENT_ERRORS = frozenset(
    {
        errno.ECONNREFUSED,
        errno.EHOSTUNREACH,
        errno.ENETUNREACH,
        errno.ETIMEDOUT,
        errno.ENOBUFS,
        errno.EAGAIN,
        errno.EWOULDBLOCK,
        errno.ENETDOWN,
        errno.EINTR,
    }
)


class SemtechUDP:
    """A packet-forwarder endpoint with explicit network acknowledgement state.

    Call ``poll`` regularly even when no uplinks arrive. Handle each returned
    downlink exactly once and call ``acknowledge_downlink`` after the scheduler
    accepts or rejects it. Keep actual TX outcomes in the runtime's journal.
    """

    def __init__(
        self,
        server: tuple[str, int],
        gateway_id: str,
        *,
        clock: GatewayClock | None = None,
        now=time.monotonic,
        emit=None,
        allowed_frequencies=RU864_CHANNELS,
        tx_powers=(2,),
        pull_interval=5.0,
        ack_timeout=2.0,
        max_pending=256,
        max_ahead=30.0,
    ):
        try:
            identity = bytes.fromhex(gateway_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("Gateway ID must contain exactly 16 hexadecimal digits") from exc
        if len(identity) != 8 or len(gateway_id) != 16:
            raise ValueError("Gateway ID must contain exactly 16 hexadecimal digits")
        if (
            len(server) != 2
            or not isinstance(server[0], str)
            or type(server[1]) is not int
            or not 1 <= server[1] <= 65535
        ):
            raise ValueError("Server requires a host and UDP port in 1..65535")
        for value in (pull_interval, ack_timeout, max_ahead):
            if not 0 < finite_time(value) <= 60:
                raise ValueError("Transport intervals must lie in (0, 60] seconds")
        if type(max_pending) is not int or not 1 <= max_pending <= 4096:
            raise ValueError("Pending transport capacity must lie in 1..4096")
        self.gateway_id = gateway_id.lower()
        self._identity = identity
        self.clock = clock if clock is not None else GatewayClock(origin=now())
        self.now = now
        self.emit = emit if emit is not None else lambda kind, **values: None
        self.allowed_frequencies = tuple(allowed_frequencies)
        self.tx_powers = tuple(tx_powers)
        self.pull_interval = pull_interval
        self.ack_timeout = ack_timeout
        self.max_pending = max_pending
        self.max_ahead = max_ahead
        self._next_pull = now()
        self._acks = {}
        self._requests = {}
        self._seen = OrderedDict()
        self._sequence = 0
        self._closed = False
        self.statistics = GatewayStatistics()
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self._socket.connect(server)
            self._socket.setblocking(False)
        except BaseException:
            self._socket.close()
            raise

    @property
    def local_address(self):
        return self._socket.getsockname()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        if not self._closed:
            self._closed = True
            self._socket.close()
            self._acks.clear()
            self._requests.clear()
            self._seen.clear()

    def _send(self, kind, token, body=None):
        if self._closed:
            raise RuntimeError("Packet forwarder is closed")
        payload = b"" if body is None else json.dumps(body, separators=(",", ":"), allow_nan=False).encode()
        packet = bytes((2,)) + token + bytes((kind,)) + self._identity + payload
        if len(packet) > MAX_DATAGRAM:
            raise ValueError("Outbound datagram exceeds transport limit")
        try:
            sent = self._socket.send(packet)
        except OSError as exc:
            self._network_error(exc, "send")
            return False
        if sent != len(packet):
            raise OSError("UDP socket did not send the complete datagram")
        return True

    def _network_error(self, error, operation):
        if error.errno not in TRANSIENT_ERRORS:
            raise error
        self.emit("network_unavailable", operation=operation, errno=error.errno, reason=str(error))

    def _request(self, kind, body=None):
        self._expire()
        if len(self._acks) >= self.max_pending:
            raise BufferError("Too many unacknowledged UDP requests")
        expected = PUSH_ACK if kind == PUSH_DATA else PULL_ACK
        for _ in range(65536):
            token = secrets.token_bytes(2)
            if (expected, token) not in self._acks:
                break
        else:
            raise BufferError("UDP token space is exhausted")
        if not self._send(kind, token, body):
            return None
        self._acks[(expected, token)] = self.now()
        if kind == PUSH_DATA:
            self.statistics.pushes += 1
        return token

    def send_uplink(self, packet: Uplink):
        if not isinstance(packet, Uplink):
            raise TypeError("send_uplink requires validated Uplink metadata")
        self.statistics.received += 1
        token = self._request(PUSH_DATA, {"rxpk": [packet.rxpk(self.clock)]})
        if token is None:
            self.emit(
                "uplink_network_drop", bytes=len(packet.payload), tmst=self.clock.to_tmst(packet.end_time)
            )
            return None
        self.statistics.forwarded += 1
        self.emit("uplink_forwarded", token=token.hex(), tmst=self.clock.to_tmst(packet.end_time))
        return token

    def send_status(self, *, tx_count=0):
        """Report traffic counts; the runtime supplies successful TX completions."""
        return self._request(PUSH_DATA, {"stat": self.statistics.status(tx_count)})

    def _ack(self, token, error):
        self._send(TX_ACK, token, {"txpk_ack": {"error": error}})

    def acknowledge_downlink(self, request: Downlink, error="NONE"):
        if error not in TX_ERRORS:
            raise ValueError("Unknown Semtech TX acknowledgement status")
        pending = self._requests.get(request.request_id)
        if pending is None or pending[0] != request:
            raise ValueError("Downlink is not an outstanding request of this transport")
        self._ack(request.token, error)
        self._requests.pop(request.request_id)
        key = pending[1]
        self._seen[key] = (self.now(), error)
        self.emit(
            "downlink_ack",
            request_id=request.request_id,
            token=request.token.hex(),
            error=error,
            meaning="scheduler_acceptance_not_RF_completion",
        )

    def _expire(self):
        now = self.now()
        for key, sent_at in list(self._acks.items()):
            if now - sent_at >= self.ack_timeout:
                del self._acks[key]
                self.emit("ack_timeout", message="push" if key[0] == PUSH_ACK else "pull", token=key[1].hex())
        # Completed duplicates are remembered for a bounded scheduling horizon.
        for key, (seen_at, status) in list(self._seen.items()):
            if status is not None and now - seen_at > max(60.0, self.max_ahead):
                del self._seen[key]

    def _remember(self, key, status=None):
        self._seen[key] = (self.now(), status)
        while len(self._seen) > 2 * self.max_pending:
            # Outstanding requests cannot be evicted from duplicate protection.
            completed = next((key for key, (_, value) in self._seen.items() if value is not None), None)
            if completed is None:
                break
            del self._seen[completed]

    def _receive_downlink(self, token, body):
        key = (token, hashlib.sha256(body).digest())
        if key in self._seen:
            _, status = self._seen[key]
            if status is not None:
                self._ack(token, status)
            self.emit("duplicate_downlink", token=token.hex())
            return None
        self.statistics.downlinks += 1
        try:
            request = parse_downlink(
                body,
                token=token,
                clock=self.clock,
                now=self.now(),
                allowed_frequencies=self.allowed_frequencies,
                tx_powers=self.tx_powers,
                max_ahead=self.max_ahead,
            )
            if len(self._requests) >= self.max_pending:
                raise DownlinkRejected("COLLISION_PACKET", "Downlink queue is full")
        except DownlinkRejected as exc:
            self._ack(token, exc.error)
            self._remember(key, exc.error)
            self.emit("downlink_rejected", token=token.hex(), error=exc.error, reason=str(exc))
            return None
        self._sequence += 1
        request = replace(request, request_id=self._sequence)
        self._requests[request.request_id] = (request, key)
        self._remember(key)
        return request

    def _receive(self, packet):
        if len(packet) < 4 or len(packet) > MAX_DATAGRAM or packet[0] != 2:
            self.emit("invalid_datagram", reason="version_or_length", length=len(packet))
            return None
        token, kind = packet[1:3], packet[3]
        if kind == PULL_RESP:
            return self._receive_downlink(token, packet[4:])
        if kind not in (PUSH_ACK, PULL_ACK) or len(packet) != 4:
            self.emit("invalid_datagram", reason="type_or_ack_length", length=len(packet))
            return None
        sent_at = self._acks.pop((kind, token), None)
        if sent_at is None:
            self.emit("unexpected_ack", token=token.hex(), message="push" if kind == PUSH_ACK else "pull")
            return None
        if kind == PUSH_ACK:
            self.statistics.push_acks += 1
        self.emit(
            "push_ack" if kind == PUSH_ACK else "pull_ack", token=token.hex(), elapsed=self.now() - sent_at
        )
        return None

    def poll(self, timeout=0.0) -> list[Downlink]:
        """Send due keepalive and drain at most 64 datagrams; never perform RF."""
        if not 0 <= finite_time(timeout) <= 1.0:
            raise ValueError("Poll timeout must lie in 0..1 seconds")
        if self._closed:
            raise RuntimeError("Packet forwarder is closed")
        self._expire()
        if self.now() >= self._next_pull:
            self._request(PULL_DATA)
            self._next_pull = self.now() + self.pull_interval
        ready, _, _ = select.select([self._socket], [], [], timeout)
        requests = []
        if not ready:
            return requests
        for _ in range(64):
            try:
                packet = self._socket.recv(MAX_DATAGRAM + 1)
            except BlockingIOError:
                break
            except OSError as exc:
                self._network_error(exc, "receive")
                break
            request = self._receive(packet)
            if request is not None:
                requests.append(request)
        return requests
