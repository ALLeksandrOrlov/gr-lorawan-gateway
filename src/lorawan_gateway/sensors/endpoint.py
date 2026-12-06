"""Sensor endpoint data and exclusive serial transport shared by adapters."""

import threading
from dataclasses import dataclass


class DeferredTransmission(RuntimeError):
    """The endpoint declined RF until a known quiet-time boundary."""

    def __init__(self, seconds):
        super().__init__(f"Radio requires {seconds:g} seconds before transmission")
        self.seconds = seconds


@dataclass(frozen=True)
class Downlink:
    port: int
    payload: bytes
    window: int
    counter: int


@dataclass(frozen=True)
class UplinkResult:
    counter: int
    frequency_mhz: float
    datarate: int
    receive_window: int


class SerialStream:
    """Let the client's reader finish before pyserial invalidates its fd.

    DongLoRa closes the transport from its owner thread while its reader may
    still be inside read(). Cancelling that read and serializing close with
    reads avoids an fd=None race, also observed through Linux USB/IP.
    """

    def __init__(self, stream):
        self.stream = stream
        self.read_lock = threading.Lock()
        self.close_lock = threading.Lock()
        self.closing = threading.Event()

    def read(self, length=1):
        with self.read_lock:
            if self.closing.is_set():
                return b""
            return self.stream.read(length)

    def write(self, data):
        return self.stream.write(data)

    def flush(self):
        self.stream.flush()

    def close(self):
        with self.close_lock:
            if self.closing.is_set():
                return
            self.closing.set()
            self.stream.cancel_read()
            with self.read_lock:
                self.stream.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def open_serial(port):
    """Open a bounded, exclusive serial stream without deliberate reset pulses."""
    import serial

    stream = serial.Serial(port=None, baudrate=115200, timeout=0.05, write_timeout=2, exclusive=True)
    stream.dtr = False
    stream.rts = False
    stream.port = port
    stream.open()
    return SerialStream(stream)
