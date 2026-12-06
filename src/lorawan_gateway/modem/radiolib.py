"""Typed Python boundary to the desktop RadioLib PhysicalLayer adapter.

Each process owns one RadioLib node. The C++ stack calls these callbacks on
its owner thread, while DongLoRa's official Session reads USB independently.
Callback exceptions are retained and raised after the native operation.
"""

import ctypes as ct
import os
import sys
from pathlib import Path

from ..network.config import hex_identifier
from ..network.stack import project_root


class Configuration(ct.Structure):
    _fields_ = [
        ("frequency", ct.c_uint32),
        ("preamble", ct.c_uint16),
        ("sf", ct.c_uint8),
        ("downlink", ct.c_uint8),
        ("power", ct.c_int8),
    ]


class Packet(ct.Structure):
    _fields_ = [("data", ct.c_uint8 * 255), ("rssi", ct.c_float), ("snr", ct.c_float)]


class Exchange(ct.Structure):
    _fields_ = [
        ("counter", ct.c_uint32),
        ("down_counter", ct.c_uint32),
        ("frequency", ct.c_float),
        ("down_length", ct.c_uint16),
        ("datarate", ct.c_uint8),
        ("down_port", ct.c_uint8),
        ("down_bytes", ct.c_uint8 * 255),
    ]


Callback = ct.CFUNCTYPE(ct.c_int, ct.c_int, ct.c_void_p, ct.c_size_t, ct.c_uint32)

# RadioLib 7.8.1 also returns this for packets addressed to another device.
# sendReceive has already advanced FCntUp before it validates that downlink.
DOWNLINK_MALFORMED = -1102
MIC_MISMATCH = -1112
REJECTED_DOWNLINKS = frozenset({DOWNLINK_MALFORMED, MIC_MISMATCH})


def byte_buffer(value):
    return (ct.c_uint8 * len(value)).from_buffer_copy(value)


def load_library(path=None):
    path = path or os.environ.get("LWG_RADIOLIB_LIBRARY")
    if path is None:
        suffix = "dylib" if sys.platform == "darwin" else "so"
        path = project_root() / f".tools/modem-build/liblorawan_modem.{suffix}"
    library = ct.CDLL(str(Path(path).resolve()))
    signatures = {
        "create": ([Callback, ct.c_uint64, ct.c_uint64, ct.c_void_p], ct.c_void_p),
        "destroy": ([ct.c_void_p], None),
        "nonces_size": ([], ct.c_size_t),
        "session_size": ([], ct.c_size_t),
        "load": ([ct.c_void_p, ct.c_void_p, ct.c_void_p], ct.c_int),
        "save": ([ct.c_void_p, ct.c_void_p, ct.c_void_p], None),
        "join": ([ct.c_void_p, ct.c_uint16], ct.c_int),
        "address": ([ct.c_void_p], ct.c_uint32),
        "wait": ([ct.c_void_p], ct.c_uint32),
        "exchange": ([ct.c_void_p, ct.c_void_p, ct.c_size_t, ct.c_uint8, ct.POINTER(Exchange)], ct.c_int),
    }
    for name, (arguments, result) in signatures.items():
        function = getattr(library, f"lw_{name}")
        function.argtypes = arguments
        function.restype = result
    return library


class RadioLibNode:
    def __init__(self, modem, dev_eui, join_eui, app_key, *, library=None, before_transmit=None):
        dev_eui = hex_identifier(dev_eui, 16, "DevEUI")
        join_eui = hex_identifier(join_eui, 16, "JoinEUI")
        if not isinstance(app_key, bytes) or len(app_key) != 16:
            raise ValueError("AppKey must contain exactly 16 bytes")
        self.modem = modem
        self.library = load_library(library)
        self.before_transmit = before_transmit or (lambda payload: None)
        self.failure = None
        self.callback = Callback(self._dispatch)
        self.pointer = self.library.lw_create(
            self.callback, int(join_eui, 16), int(dev_eui, 16), byte_buffer(app_key)
        )
        if not self.pointer:
            raise RuntimeError("RadioLib supports one modem per process; start a separate sensor process")

    def _dispatch(self, operation, address, length, argument):
        try:
            return self._operation(operation, address, length)
        except Exception as exc:
            self.failure = exc
            return -1

    def _operation(self, operation, address, length):
        if operation == 1:
            config = Configuration.from_address(address)
            self.modem.configure(
                config.frequency, config.sf, config.preamble, bool(config.downlink), config.power
            )
        elif operation == 2:
            payload = ct.string_at(address, length)
            self.before_transmit(payload)
            self.modem.start_transmit(payload)
        elif operation == 3:
            return int(self.modem.poll_transmit())
        elif operation == 4:
            self.modem.start_receive()
        elif operation == 5:
            incoming = self.modem.poll_receive()
            if incoming is not None:
                if not 1 <= len(incoming.data) <= 255:
                    raise ValueError("Invalid modem payload length")
                packet = Packet.from_address(address)
                ct.memmove(address, incoming.data, len(incoming.data))
                packet.rssi = incoming.rssi_dbm
                packet.snr = incoming.snr_db
                return len(incoming.data)
        elif operation == 6:
            self.modem.standby()
        else:
            raise ValueError("Unknown native modem operation")
        return 0

    def checked(self, code, accepted):
        if self.failure is not None:
            raise RuntimeError(f"RadioLib modem operation failed: {self.failure}") from self.failure
        if code not in accepted:
            raise RuntimeError(f"RadioLib returned {code}")

    def load(self, nonces, session=None):
        if len(nonces) != self.library.lw_nonces_size():
            raise ValueError("Incompatible RadioLib nonce buffer")
        if session is not None and len(session) != self.library.lw_session_size():
            raise ValueError("Incompatible RadioLib session buffer")
        code = self.library.lw_load(
            self.pointer, byte_buffer(nonces), None if session is None else byte_buffer(session)
        )
        self.checked(code, {0, -1117})

    def save(self):
        nonces = (ct.c_uint8 * self.library.lw_nonces_size())()
        session = (ct.c_uint8 * self.library.lw_session_size())()
        self.library.lw_save(self.pointer, nonces, session)
        return bytes(nonces), bytes(session)

    def join(self, nonce):
        if type(nonce) is not int or not 0 <= nonce < 65535:
            raise ValueError("DevNonce must be an unused 16-bit value")
        self.checked(self.library.lw_join(self.pointer, nonce), {-1118})

    @property
    def address(self):
        return self.library.lw_address(self.pointer)

    @property
    def wait_seconds(self):
        return self.library.lw_wait(self.pointer) / 1000

    def transmit(self, payload, port):
        if not isinstance(payload, bytes) or len(payload) > 242:
            raise ValueError("Application payload must be bytes with length at most 242")
        if type(port) is not int or not 1 <= port <= 223:
            raise ValueError("Application FPort must be between 1 and 223")
        exchange = Exchange()
        code = self.library.lw_exchange(
            self.pointer, byte_buffer(payload), len(payload), port, ct.byref(exchange)
        )
        self.checked(code, {0, 1, 2} | REJECTED_DOWNLINKS)
        return code, exchange

    def close(self):
        if self.pointer:
            self.library.lw_destroy(self.pointer)
            self.pointer = None
