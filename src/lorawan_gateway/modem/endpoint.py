"""A sensor endpoint whose LoRaWAN session lives entirely on the computer."""

import json
import math
import os
import time
from pathlib import Path

from donglora.errors import TimeoutError_
from donglora.info import Capability, RadioChipId
from donglora.session import Session

from ..network.config import load_registrations, public_bench_registrations
from ..network.stack import private_json
from ..radio import RadioProfile
from ..sensors.codec import TELEMETRY_PORT
from ..sensors.endpoint import DeferredTransmission, Downlink, UplinkResult, open_serial
from .radiolib import REJECTED_DOWNLINKS, RadioLibNode
from .transport import DongLoRaTransport


class RadioLibEndpoint:
    """One exclusive USB connection, native node and durable MAC state file.

    A dirty session is never resumed. Before a JoinRequest, reserve the next
    DevNonce durably. Before any RF submission, save the quiet-time boundary.
    Losing a response can waste a nonce or require a new join, but cannot
    silently reuse a transmitted frame counter after a restart.
    """

    def __init__(self, config, *, state_directory, nonce_floor=None, timeout=30, record_sink=None):
        if config.device_class != "A":
            raise ValueError("The desktop radio adapter currently supports Class A")
        registrations = (
            load_registrations(Path(config.credentials_file))
            if config.credentials_file
            else public_bench_registrations()
        )
        self.credentials = next((row for row in registrations if row.dev_eui == config.dev_eui), None)
        if self.credentials is None or self.credentials.device_class != config.device_class:
            raise ValueError("Matching OTAA credentials and device class are required for this DevEUI")
        self.config = config
        self.path = Path(state_directory) / f"{config.dev_eui}.mac.json"
        self.record_sink = record_sink or (lambda record: None)
        self.session = None
        self.modem = None
        self.node = None
        self.downlinks = []
        if nonce_floor is None:
            nonce_floor = config.nonce_floor
        if self.path.exists():
            self.state = json.loads(self.path.read_text())
            if self.state.get("version") != 1 or self.state.get("dev_eui") != config.dev_eui:
                raise ValueError("Incompatible modem state identity or version")
            self._validate_state()
            if nonce_floor is not None and nonce_floor > self.state.get("nonce_floor", -1):
                raise ValueError("Saved host state has a lower DevNonce boundary than configured")
        else:
            if type(nonce_floor) is not int or not 0 <= nonce_floor < 65535:
                raise ValueError("First use requires --nonce-floor above every previously used DevNonce")
            self.state = dict(
                version=1, dev_eui=config.dev_eui, nonce_floor=nonce_floor, dirty=True, quiet_until=0
            )
            self._save()

    def _validate_state(self):
        """Reject damaged persistence before it can affect RF or nonce use."""
        floor = self.state.get("nonce_floor")
        quiet = self.state.get("quiet_until")
        if type(floor) is not int or not 0 <= floor <= 65535:
            raise ValueError("Invalid saved DevNonce boundary")
        if type(self.state.get("dirty")) is not bool:
            raise ValueError("Invalid saved session completion flag")
        if type(quiet) not in {int, float} or not math.isfinite(quiet) or quiet < 0:
            raise ValueError("Invalid saved radio quiet-time boundary")

    def _save(self):
        private_json(self.path, self.state)
        descriptor = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def record(self, **values):
        self.record_sink(
            json.dumps({"source": "host_modem", "host_monotonic": time.monotonic(), **values}, sort_keys=True)
        )

    def connect(self):
        self.session = Session(open_serial(self.config.port))
        # Opening a CP2102 can reboot the board. Its ASCII boot log may consume
        # the first COBS response. Repeating PING is safe and sends no RF.
        for attempt in range(3):
            try:
                self.session.ping(timeout=1)
                break
            except TimeoutError_:
                if attempt == 2:
                    raise
        info = self.session.get_info(timeout=5)
        version = (info.fw_major, info.fw_minor, info.fw_patch)
        if info.proto_major != 1 or version != (1, 5, 2) or info.chip != RadioChipId.SX1262:
            raise ValueError("Expected the tested DongLoRa 1.5.2 UART SX1262 firmware")
        # This release calls its framed protocol v2, but GET_INFO advertises
        # major=1 and omits the implemented IQ capability. SET_CONFIG readback
        # verifies the actual inversion setting before opening an RX window.
        if not info.supports(Capability.LORA):
            raise ValueError("Modem lacks LoRa")
        uid = info.mcu_uid.hex()
        if self.state.get("modem_uid", uid) != uid:
            raise ValueError("MAC state belongs to another USB modem")
        self.state["modem_uid"] = uid
        self._save()
        self.modem = DongLoRaTransport(self.session, record=self.record)
        self.modem.start_keepalive()
        self.node = RadioLibNode(
            self.modem,
            self.config.dev_eui,
            self.credentials.join_eui,
            bytes.fromhex(self.credentials.app_key),
            before_transmit=self._reserve_transmission,
        )
        return {
            "firmware": f"{info.fw_major}.{info.fw_minor}.{info.fw_patch}",
            "modem_uid": uid,
            "lorawan_stack": "RadioLib 7.8.1 on host",
            "dev_eui": self.config.dev_eui,
        }

    def _quiet(self):
        remaining = self.state["quiet_until"] - time.time()
        if remaining > 0:
            raise DeferredTransmission(remaining + 0.05)

    def _reserve_transmission(self, payload):
        self._quiet()
        config = self.modem.configuration
        profile = RadioProfile(frequency=config.freq_hz, sf=config.sf)
        # A lost TX_DONE may hide an emitted packet. Reserve silence before
        # sending and retain it across process restarts, including on errors.
        self.state["quiet_until"] = time.time() + max(10, profile.airtime(len(payload)) * 100)
        self._save()

    def _snapshot(self, *, dirty):
        nonces, session = self.node.save()
        self.state.update(nonces=nonces.hex(), session=session.hex(), dirty=dirty)
        self._save()

    def activate(self):
        self._quiet()
        nonces = self.state.get("nonces")
        if self.config.activation == "resume":
            if self.state["dirty"] or not nonces or not self.state.get("session"):
                raise RuntimeError("A clean host session is required for resume; select join")
            self.node.load(bytes.fromhex(nonces), bytes.fromhex(self.state["session"]))
        else:
            if nonces:
                self.node.load(bytes.fromhex(nonces))
            nonce = self.state["nonce_floor"]
            if not 0 <= nonce < 65535:
                raise RuntimeError("DevNonce space exhausted")
            self.state.update(nonce_floor=nonce + 1, dirty=True)
            self._save()
            self.record(event="join_started", dev_nonce=nonce)
            try:
                self.node.join(nonce)
            except BaseException:
                self._snapshot(dirty=True)
                raise
            self._snapshot(dirty=False)
        return {"active": "1", "class": "A", "dev_addr": f"{self.node.address:08x}"}

    def transmit(self, payload):
        self._quiet()
        if self.node.wait_seconds:
            raise DeferredTransmission(self.node.wait_seconds + 0.05)
        self.state["dirty"] = True
        self._save()
        try:
            window, exchange = self.node.transmit(payload, TELEMETRY_PORT)
        except BaseException:
            self._snapshot(dirty=True)
            raise
        self._snapshot(dirty=False)
        if window in REJECTED_DOWNLINKS:
            # A rejected RF packet does not invalidate the completed uplink.
            # Persist the advanced counter and never expose its data as a command.
            self.record(event="downlink_rejected", code=window, counter=exchange.counter)
            window = 0
        if window > 0:
            self.downlinks.append(
                Downlink(
                    exchange.down_port,
                    bytes(exchange.down_bytes[: exchange.down_length]),
                    window,
                    exchange.down_counter,
                )
            )
        return UplinkResult(exchange.counter, exchange.frequency, exchange.datarate, window)

    def poll(self, timeout=0.1):
        self.modem.check()
        time.sleep(timeout)

    def take_downlinks(self):
        result, self.downlinks = self.downlinks, []
        return result

    def close(self):
        if self.modem is not None:
            self.modem.close()
        if self.node is not None:
            self.node.close()
        if self.session is not None:
            self.session.close()
