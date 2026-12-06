"""Closing a modem must cancel its reader before invalidating the serial fd."""

import threading
from concurrent.futures import ThreadPoolExecutor

from lorawan_gateway.sensors.endpoint import SerialStream


def test_close_cancels_active_read_and_prevents_further_reads():
    entered, cancelled = threading.Event(), threading.Event()

    class Serial:
        closed = False
        closes = 0

        def read(self, length):
            entered.set()
            assert cancelled.wait(2)
            assert not self.closed
            return b""

        def cancel_read(self):
            cancelled.set()

        def close(self):
            self.closed = True
            self.closes += 1

    serial = Serial()
    stream = SerialStream(serial)
    with ThreadPoolExecutor(max_workers=1) as pool:
        reading = pool.submit(stream.read, 1)
        assert entered.wait(1)
        stream.close()
        assert reading.result(timeout=1) == b""
    assert stream.read() == b""
    stream.close()
    assert serial.closes == 1
