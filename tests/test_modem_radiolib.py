"""Exercise the compiled desktop stack against real LoRaWAN wire frames."""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from lorawan_gateway import lorawan
from lorawan_gateway.modem.radiolib import DOWNLINK_MALFORMED, MIC_MISMATCH, RadioLibNode


def test_short_key_is_rejected_before_native_code_can_read_it():
    with pytest.raises(ValueError, match="16 bytes"):
        RadioLibNode(None, "0000000000000001", "0102030405060708", b"short")


@pytest.mark.parametrize("reply", ["valid", "foreign", "bad_mic", "truncated"])
def test_desktop_radiolib_joins_through_its_packet_adapter(reply):
    suffix = "dylib" if sys.platform == "darwin" else "so"
    library = Path(f".tools/modem-build/liblorawan_modem.{suffix}")
    if not library.exists():
        pytest.skip("Build the optional desktop RadioLib adapter first")
    key = bytes([1]) * 16
    observed = []
    uplinks = []
    session_keys = lorawan.derive_session(key, 1, 0, 100, 0x02000001)

    class Modem:
        packet = None

        def standby(self):
            pass

        def configure(self, frequency, sf, preamble, downlink, power):
            assert power == 2
            observed.append((frequency, sf, preamble, downlink))

        def start_transmit(self, packet):
            if packet[0] == 0:
                assert lorawan.read_join_request(key, packet) == (0x0102030405060708, 1, 100)
                self.packet = lorawan.join_accept(key, 1, 0, 0x02000001)
            else:
                frame = lorawan.read_data(session_keys, packet, -1)
                assert frame.counter == len(uplinks)
                assert frame.payload == b"hello"
                uplinks.append(frame)
                keys = session_keys
                if reply == "foreign" and len(uplinks) == 1:
                    keys = lorawan.derive_session(key, 1, 0, 100, 0x02000002)
                self.packet = lorawan.data_frame(keys, len(uplinks) - 1, b"received", downlink=True, port=11)
                if len(uplinks) == 1:
                    if reply == "bad_mic":
                        self.packet = self.packet[:-1] + bytes([self.packet[-1] ^ 1])
                    elif reply == "truncated":
                        self.packet = self.packet[:5]

        def poll_transmit(self):
            return True

        def start_receive(self):
            pass

        def poll_receive(self):
            packet, self.packet = self.packet, None
            if packet:
                return SimpleNamespace(data=packet, rssi_dbm=-50, snr_db=10)

    node = RadioLibNode(Modem(), "0000000000000001", "0102030405060708", key, library=library)
    try:
        node.join(100)
        assert node.address == 0x02000001
        nonces, session = node.save()
        assert nonces and session
        assert observed[0] == (868900000, 7, 8, False) or observed[0] == (869100000, 7, 8, False)
        assert observed[-1][3] is True
    finally:
        node.close()
    restored = RadioLibNode(Modem(), "0000000000000001", "0102030405060708", key, library=library)
    try:
        restored.load(nonces, session)
        window, exchange = restored.transmit(b"hello", 10)
        expected = {
            "valid": 1,
            "foreign": DOWNLINK_MALFORMED,
            "bad_mic": MIC_MISMATCH,
            "truncated": DOWNLINK_MALFORMED,
        }
        assert window == expected[reply]
        assert exchange.counter == 0
        if reply == "valid":
            assert exchange.down_port == 11
            assert bytes(exchange.down_bytes[: exchange.down_length]) == b"received"
        else:
            assert exchange.down_length == 0
        # Save and restore after a rejected frame as the endpoint does on disk.
        # The next uplink must retain the session and advance its counter.
        nonces, session = restored.save()
    finally:
        restored.close()
    next_node = RadioLibNode(Modem(), "0000000000000001", "0102030405060708", key, library=library)
    try:
        next_node.load(nonces, session)
        window, exchange = next_node.transmit(b"hello", 10)
        assert window == 1
        assert exchange.counter == 1
        assert bytes(exchange.down_bytes[: exchange.down_length]) == b"received"
    finally:
        next_node.close()
