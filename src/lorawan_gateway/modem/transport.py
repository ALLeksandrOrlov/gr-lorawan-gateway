"""Adapt the official DongLoRa client without automatic RF retransmission.

The protocol's Session correlates commands and reads events in its own thread.
A separate worker waits for TX_DONE, allowing RadioLib to keep its normal
nonblocking launch and interrupt-polling sequence on the calling thread.
"""

import threading
from concurrent.futures import ThreadPoolExecutor

from donglora.events import RxOrigin, SetConfigResultCode, TxResult
from donglora.modulation import LoRaBandwidth, LoRaCodingRate, LoRaConfig


class DongLoRaTransport:
    def __init__(self, session, *, record):
        self.session = session
        self.record = record
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="modem-tx")
        self.transmission = None
        self.configuration = None
        self.failure = None
        self.stop = threading.Event()
        self.keepalive = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def start_keepalive(self):
        """Firmware releases an idle owner's radio after one second."""
        self.keepalive = threading.Thread(target=self._keepalive, name="modem-ping", daemon=True)
        self.keepalive.start()

    def _keepalive(self):
        try:
            while not self.stop.wait(0.25):
                self.session.ping(timeout=1)
        except Exception as exc:
            self.failure = exc

    def check(self):
        if self.failure is not None:
            raise RuntimeError("DongLoRa connection failed") from self.failure

    def configure(self, frequency, sf, preamble, downlink, power=2):
        self.check()
        if frequency not in {868900000, 869100000} or not 7 <= sf <= 12:
            raise ValueError("The bench supports two RU864 channels and SF7..12")
        if not -9 <= power <= 2:
            raise ValueError("The bench transmit power must be between -9 and 2 dBm")
        config = LoRaConfig(
            freq_hz=frequency,
            sf=sf,
            bw=LoRaBandwidth.KHZ_125,
            cr=LoRaCodingRate.CR_4_5,
            preamble_len=preamble,
            sync_word=0x3444,
            tx_power_dbm=power,
            payload_crc=not downlink,
            iq_invert=downlink,
        )
        result = self.session.set_config(config)
        if result.result not in {SetConfigResultCode.APPLIED, SetConfigResultCode.ALREADY_MATCHED}:
            raise RuntimeError("DongLoRa refused the radio configuration")
        if result.current != config:
            raise RuntimeError("DongLoRa applied a different radio configuration")
        self.configuration = config
        self.record(event="configured", frequency_hz=frequency, sf=sf, downlink=downlink, power_dbm=power)

    def start_transmit(self, payload):
        self.check()
        if self.transmission is not None and not self.transmission.done():
            raise RuntimeError("An unfinished transmission already owns the modem")
        self.record(event="tx_submitted", payload_hex=payload.hex())
        # A timeout has an uncertain RF outcome. Session sends exactly once;
        # the higher-level Dongle client's reconnect/retry policy is bypassed.
        self.transmission = self.executor.submit(self.session.transmit, payload, skip_cad=True, timeout=10)

    def poll_transmit(self):
        self.check()
        if self.transmission is None or not self.transmission.done():
            return False
        result = self.transmission.result()
        if result.result != TxResult.TRANSMITTED:
            raise RuntimeError(f"DongLoRa did not transmit: {result.result.name}")
        self.record(event="tx_done", airtime_us=result.airtime_us)
        self.transmission = None
        return True

    def start_receive(self):
        self.check()
        while self.session.next_rx(timeout=0) is not None:
            pass
        self.session.rx_start()
        self.record(event="rx_started")

    def poll_receive(self):
        self.check()
        packet = self.session.next_rx(timeout=0)
        if packet is None:
            return None
        if packet.origin != RxOrigin.OTA:
            self.record(event="local_loopback_discarded")
            return None
        self.record(
            event="rx_packet",
            payload_hex=packet.data.hex(),
            rssi_dbm=packet.rssi_dbm,
            snr_db=packet.snr_db,
            device_timestamp_us=packet.timestamp_us,
            crc_valid=packet.crc_valid,
            packets_dropped=packet.packets_dropped,
        )
        return packet

    def standby(self):
        self.check()
        # A fresh modem is already idle and rejects RX_STOP until configured.
        if self.configuration is not None:
            self.session.rx_stop()

    def close(self):
        self.stop.set()
        if self.keepalive is not None:
            self.keepalive.join(timeout=2)
        self.executor.shutdown(wait=True)
